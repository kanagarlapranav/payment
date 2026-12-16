import os
import re
import json
import sqlite3
import hashlib
import threading
import uuid
import asyncio
from decimal import Decimal
from typing import Optional, Any
from pathlib import Path
from datetime import datetime
from config import DATA_DIR, DB_PATH, TELEGRAM_GROUP_ID, TELEGRAM_USER_ID, logger
from database.db import get_db_connection, LEDGER_LOCK
from utils.dates import utc_now_iso, build_occurred_at, parse_utc_iso
from utils.validation import (
    parse_decimal_amount,
    validate_transaction_type,
    validate_uid,
    validate_string_length,
    CENT,
)

BACKUP_JSON_PATH = DATA_DIR / 'backup_transactions.json'
EXPORT_LOCK = threading.RLock()

class RestoreAborted(Exception):
    """Exception raised when database restore or import must abort and roll back all changes."""
    pass

def export_database_to_json(output_path: Path = None, version: int = None) -> dict:
    """
    Exports all transactions (including tombstones), custom menu items, budgets, and settings
    to a versioned JSON structure (Format v2) and saves to disk atomically under EXPORT_LOCK and LEDGER_LOCK.
    Refuses to overwrite existing backup if the database has 0 transactions (Zero-Data-Loss protection).
    Does NOT increment revision on export (revision increases per committed mutation).
    """
    path = output_path or BACKUP_JSON_PATH
    with EXPORT_LOCK:
        with LEDGER_LOCK:
            try:
                with get_db_connection() as conn:
                    cursor = conn.cursor()
                    
                    # Check database initialization and backup blocked status
                    cursor.execute("SELECT value FROM settings WHERE key = 'database_initialized'")
                    i_row = cursor.fetchone()
                    is_initialized = bool(i_row and i_row['value'] in ('1', 'true', 'True'))

                    cursor.execute("SELECT value FROM settings WHERE key = 'backup_blocked'")
                    b_row = cursor.fetchone()
                    is_blocked = bool(b_row and b_row['value'] in ('1', 'true', 'True'))

                    cursor.execute("SELECT COUNT(*) FROM transactions")
                    total_rows = cursor.fetchone()[0]
                    
                    if not is_initialized and total_rows == 0:
                        logger.warning("Database is uninitialized with 0 transactions. Refusing backup export to prevent overwriting cloud state before restore.")
                        return {}

                    if is_blocked:
                        logger.warning("Backup is currently blocked (backup_blocked=1). Refusing backup export.")
                        return {}

                    cursor.execute("SELECT * FROM transactions ORDER BY occurred_at ASC, created_at ASC, id ASC")
                    tx_rows = []
                    while True:
                        row = cursor.fetchone()
                        if row is None:
                            break
                        tx = dict(row)
                        for k, v in tx.items():
                            if isinstance(v, (datetime, )):
                                tx[k] = v.isoformat()
                            elif v is not None and not isinstance(v, (int, float, str, bool)):
                                tx[k] = str(v)
                        tx_rows.append(tx)
                                
                    # Fetch settings (do NOT increment revision on export)
                    cursor.execute("SELECT key, value FROM settings")
                    settings = {row['key']: row['value'] for row in cursor.fetchall()}
                    rev = int(settings.get('backup_revision', '1'))

                    # Ensure database_id exists
                    db_id = settings.get('database_id')
                    now_utc = utc_now_iso()
                    if not db_id:
                        db_id = str(uuid.uuid4())
                        cursor.execute(
                            "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('database_id', ?, ?)",
                            (db_id, now_utc)
                        )
                        settings['database_id'] = db_id

                    # Fetch custom cafeteria menu dishes
                    cursor.execute("SELECT name, price, category, is_veg FROM custom_menu_items ORDER BY id ASC")
                    menu_items = [dict(row) for row in cursor.fetchall()]

                    # Fetch budgets if table exists
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='budgets'")
                    if cursor.fetchone():
                        cursor.execute("SELECT * FROM budgets")
                        budgets = [dict(row) for row in cursor.fetchall()]
                    else:
                        budgets = []

                    # Fetch workspaces, members, and workspace_settings
                    cursor.execute("SELECT * FROM workspaces")
                    workspaces = [dict(row) for row in cursor.fetchall()]
                    cursor.execute("SELECT * FROM workspace_members")
                    workspace_members = [dict(row) for row in cursor.fetchall()]
                    cursor.execute("SELECT * FROM workspace_settings")
                    workspace_settings = [dict(row) for row in cursor.fetchall()]

                    # Fetch recurring_payments if table exists
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='recurring_payments'")
                    if cursor.fetchone():
                        cursor.execute("SELECT * FROM recurring_payments")
                        recurring_payments = [dict(row) for row in cursor.fetchall()]
                    else:
                        recurring_payments = []

                    # Fetch monthly_reviews if table exists
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='monthly_reviews'")
                    if cursor.fetchone():
                        cursor.execute("SELECT * FROM monthly_reviews")
                        monthly_reviews = [dict(row) for row in cursor.fetchall()]
                    else:
                        monthly_reviews = []

                    # Fetch live transactions count and derived balance
                    cursor.execute("SELECT COUNT(*) FROM transactions WHERE deleted_at IS NULL")
                    live_count = cursor.fetchone()[0]
                    cursor.execute("SELECT value FROM settings WHERE key = 'current_balance'")
                    bal_row = cursor.fetchone()
                    current_balance = float(bal_row['value']) if bal_row else 0.0

                    # Record local backup timestamp in settings
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_local_backup_at', ?, ?)",
                        (now_utc, now_utc)
                    )
                    settings['last_local_backup_at'] = now_utc
                    conn.commit()

                export_version = version or 2
                backup_data = {
                    "version": export_version,
                    "format_version": "v3",
                    "database_id": db_id,
                    "revision": rev,
                    "exported_at": now_utc,
                    "transaction_count": len(tx_rows),
                    "live_count": live_count,
                    "empty_ledger": (live_count == 0),
                    "balance": current_balance,
                    "settings": settings,
                    "custom_menu_items": menu_items,
                    "budgets": budgets,
                    "workspaces": workspaces,
                    "workspace_members": workspace_members,
                    "workspace_settings": workspace_settings,
                    "recurring_payments": recurring_payments,
                    "monthly_reviews": monthly_reviews,
                    "transactions": tx_rows,
                }
                backup_data["checksum"] = compute_canonical_checksum(backup_data)
                
                # Atomic file write: write to .tmp file, flush, fsync, then replace
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}_{threading.get_ident()}")
                try:
                    with open(tmp_path, 'w', encoding='utf-8') as f:
                        json.dump(backup_data, f, indent=2, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                    for attempt in range(10):
                        try:
                            tmp_path.replace(path)
                            break
                        except PermissionError:
                            if attempt == 9:
                                raise
                            import time
                            time.sleep(0.02 * (attempt + 1))
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    
                logger.info(f"Exported {len(tx_rows)} transactions (v2, rev {rev}, {live_count} live, empty_ledger={live_count == 0}) to JSON backup at {path}")
                return backup_data
            except Exception as e:
                logger.error(f"Error exporting database to JSON: {e}", exc_info=True)
                return {}

def export_workspace_backup(workspace_id: str, output_path: Path = None) -> dict:
    """
    Exports all data belonging exclusively to a tenant workspace (transactions, members,
    workspace_settings, custom_menu_items) to an isolated JSON backup with Format v2 checksum.
    Saves atomically under EXPORT_LOCK and LEDGER_LOCK.
    """
    if not workspace_id:
        return {}
    
    from database.queries import get_workspace_by_id, get_all_workspace_members, get_balance_setting
    ws = get_workspace_by_id(workspace_id)
    if not ws:
        logger.warning(f"Cannot export backup: workspace '{workspace_id}' not found.")
        return {}

    path = output_path or (DATA_DIR / f'backup_workspace_{workspace_id}.json')
    with EXPORT_LOCK:
        with LEDGER_LOCK:
            try:
                with get_db_connection() as conn:
                    cursor = conn.cursor()
                    
                    # Fetch workspace transactions
                    cursor.execute(
                        "SELECT * FROM transactions WHERE workspace_id = ? ORDER BY occurred_at ASC, created_at ASC, id ASC",
                        (str(workspace_id),)
                    )
                    tx_rows = [dict(row) for row in cursor.fetchall()]
                    for tx in tx_rows:
                        for k, v in tx.items():
                            if isinstance(v, (datetime, )):
                                tx[k] = v.isoformat()
                            elif v is not None and not isinstance(v, (int, float, str, bool)):
                                tx[k] = str(v)

                    # Fetch workspace settings
                    cursor.execute(
                        "SELECT key, value FROM workspace_settings WHERE workspace_id = ?",
                        (str(workspace_id),)
                    )
                    settings = {row['key']: row['value'] for row in cursor.fetchall()}
                    
                    # Fetch members
                    members = get_all_workspace_members(workspace_id)
                    members_data = []
                    for m in members:
                        m_dict = dict(m)
                        for k, v in m_dict.items():
                            if isinstance(v, datetime):
                                m_dict[k] = v.isoformat()
                        members_data.append(m_dict)

                    # Fetch custom cafeteria menu dishes for this workspace
                    cursor.execute(
                        "SELECT name, price, category, is_veg FROM custom_menu_items WHERE workspace_id = ? ORDER BY id ASC",
                        (str(workspace_id),)
                    )
                    menu_items = [dict(row) for row in cursor.fetchall()]

                    # Fetch live count and derived balance
                    cursor.execute(
                        "SELECT COUNT(*) FROM transactions WHERE workspace_id = ? AND deleted_at IS NULL",
                        (str(workspace_id),)
                    )
                    live_count = cursor.fetchone()[0]

                    current_balance = get_balance_setting(workspace_id=workspace_id)
                    now_utc = utc_now_iso()
                    rev = int(settings.get('backup_revision', '1'))

                # Build payload for checksum
                backup_data = {
                    "version": 2,
                    "format_version": "workspace_v1",
                    "workspace_id": str(workspace_id),
                    "workspace": dict(ws),
                    "members": members_data,
                    "revision": rev,
                    "exported_at": now_utc,
                    "transaction_count": len(tx_rows),
                    "live_count": live_count,
                    "empty_ledger": (live_count == 0),
                    "balance": current_balance,
                    "settings": settings,
                    "custom_menu_items": menu_items,
                    "budgets": [],
                    "transactions": tx_rows,
                }
                checksum = compute_canonical_checksum(backup_data)
                backup_data["checksum"] = checksum

                # Atomic write
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}_{threading.get_ident()}")
                try:
                    with open(tmp_path, 'w', encoding='utf-8') as f:
                        json.dump(backup_data, f, indent=2, ensure_ascii=False)
                        f.flush()
                        os.fsync(f.fileno())
                    for attempt in range(10):
                        try:
                            tmp_path.replace(path)
                            break
                        except PermissionError:
                            if attempt == 9:
                                raise
                            import time
                            time.sleep(0.02 * (attempt + 1))
                finally:
                    if tmp_path.exists():
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass

                logger.info(f"Exported workspace {workspace_id} ({len(tx_rows)} txs, {live_count} live) to {path}")
                return backup_data
            except Exception as e:
                logger.error(f"Error exporting workspace backup: {e}", exc_info=True)
                return {}

def compute_canonical_checksum(data_dict: dict) -> str:
    """
    Computes SHA-256 over canonical JSON (sort_keys=True, ensure_ascii=False, compact separators).
    In Format v3, covers ALL restored collections including recurring_payments and monthly_reviews.
    """
    version = data_dict.get("version", 2)
    format_ver = data_dict.get("format_version")
    is_v3 = (version >= 3 or format_ver in ("v3", "global_v3"))

    payload_for_hash = {
        "version": version,
        "revision": data_dict.get("revision", 1),
        "settings": data_dict.get("settings", {}),
        "custom_menu_items": data_dict.get("custom_menu_items", []),
        "budgets": data_dict.get("budgets", []),
        "transactions": data_dict.get("transactions", []),
    }
    if is_v3:
        payload_for_hash["recurring_payments"] = data_dict.get("recurring_payments", [])
        payload_for_hash["monthly_reviews"] = data_dict.get("monthly_reviews", [])
        if "format_version" in data_dict:
            payload_for_hash["format_version"] = data_dict["format_version"]

    if "workspaces" in data_dict:
        payload_for_hash["workspaces"] = data_dict["workspaces"]
    if "workspace_members" in data_dict:
        payload_for_hash["workspace_members"] = data_dict["workspace_members"]
    if "workspace_settings" in data_dict:
        payload_for_hash["workspace_settings"] = data_dict["workspace_settings"]
    if "exported_at" in data_dict:
        payload_for_hash["exported_at"] = data_dict["exported_at"]
    if "balance" in data_dict:
        payload_for_hash["balance"] = data_dict["balance"]
    if "empty_ledger" in data_dict:
        payload_for_hash["empty_ledger"] = data_dict["empty_ledger"]
    if "workspace_id" in data_dict:
        payload_for_hash["workspace_id"] = data_dict["workspace_id"]
    if "workspace" in data_dict:
        payload_for_hash["workspace"] = data_dict["workspace"]
    if "members" in data_dict:
        payload_for_hash["members"] = data_dict["members"]
    if is_v3 and "payee_categories" in data_dict:
        payload_for_hash["payee_categories"] = data_dict["payee_categories"]

    canonical_str = json.dumps(
        payload_for_hash,
        sort_keys=True,
        ensure_ascii=False,
        separators=(',', ':')
    )
    return hashlib.sha256(canonical_str.encode('utf-8')).hexdigest()

def verify_backup_payload(data_dict: dict) -> tuple[bool, str]:
    """
    Validates backup payload schema, checksum, and every field using utils/validation.
    Returns (True, "OK") or (False, error_message).
    """
    if not isinstance(data_dict, dict):
        return False, "Payload must be a JSON object"

    version = data_dict.get("version", 1)
    format_ver = data_dict.get("format_version")
    is_v3 = (version >= 3 or format_ver in ("v3", "global_v3"))

    transactions = data_dict.get("transactions", [])
    if not isinstance(transactions, list):
        return False, "'transactions' must be a list"

    # For Format v3 backups: strictly verify complete checksum covering all collections
    if is_v3:
        checksum = data_dict.get("checksum")
        if not checksum or not isinstance(checksum, str):
            return False, "Missing or empty checksum in Format v3 backup"
        expected_checksum = compute_canonical_checksum(data_dict)
        if checksum != expected_checksum:
            return False, f"Checksum mismatch in Format v3 backup: expected {expected_checksum} but got {checksum}"
    elif version >= 2:
        logger.info("Importing legacy Format v2 backup via labeled legacy path...")
        checksum = data_dict.get("checksum")
        if not checksum or not isinstance(checksum, str):
            return False, "Missing or empty checksum in Format v2 backup"
        expected_checksum = compute_canonical_checksum(data_dict)
        if checksum != expected_checksum:
            # Check legacy v2 format (prior to extended metadata keys)
            legacy_v2_payload = {
                "version": data_dict.get("version", 2),
                "revision": data_dict.get("revision", 1),
                "settings": data_dict.get("settings", {}),
                "custom_menu_items": data_dict.get("custom_menu_items", []),
                "budgets": data_dict.get("budgets", []),
                "transactions": data_dict.get("transactions", []),
            }
            if "workspace_id" in data_dict:
                legacy_v2_payload["workspace_id"] = data_dict["workspace_id"]
            if "workspace" in data_dict:
                legacy_v2_payload["workspace"] = data_dict["workspace"]
            if "members" in data_dict:
                legacy_v2_payload["members"] = data_dict["members"]
            legacy_v2_str = json.dumps(
                legacy_v2_payload,
                sort_keys=True,
                ensure_ascii=False,
                separators=(',', ':')
            )
            legacy_v2_checksum = hashlib.sha256(legacy_v2_str.encode('utf-8')).hexdigest()
            if checksum != legacy_v2_checksum:
                # Check legacy v2 format (prior to budgets or compact separators)
                legacy_payload = {
                    "version": data_dict.get("version", 2),
                    "revision": data_dict.get("revision", 1),
                    "settings": data_dict.get("settings", {}),
                    "custom_menu_items": data_dict.get("custom_menu_items", []),
                    "transactions": data_dict.get("transactions", []),
                }
                legacy_str = json.dumps(
                    legacy_payload,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(', ', ': ')
                )
                legacy_checksum = hashlib.sha256(legacy_str.encode('utf-8')).hexdigest()
                if checksum != legacy_checksum:
                    return False, f"Checksum mismatch: expected {expected_checksum} but got {checksum}"

    # Validate every transaction entity with utils/validation
    seen_uids = set()
    for idx, tx in enumerate(transactions, 1):
        if not isinstance(tx, dict):
            return False, f"Transaction #{idx} is not a valid object"

        # Amount validation (Decimal, non-negative, non-zero, within 10 crore)
        try:
            amt = parse_decimal_amount(tx.get('amount'), allow_zero=False)
        except Exception as e:
            return False, f"Transaction #{idx} invalid amount: {e}"

        # Transaction type validation ('SENT' or 'RECEIVED')
        try:
            tt = validate_transaction_type(tx.get('transaction_type'))
        except Exception as e:
            return False, f"Transaction #{idx} invalid transaction_type: {e}"

        # UID validation (mandatory in v2, 32 hex chars, unique without duplicates)
        raw_uid = tx.get('uid')
        if version >= 2:
            if not raw_uid:
                return False, f"Transaction #{idx} missing mandatory UID in v2 backup"
            try:
                norm_uid = validate_uid(raw_uid)
            except Exception as e:
                return False, f"Transaction #{idx} invalid UID: {e}"
            if norm_uid in seen_uids:
                return False, f"Duplicate UID '{norm_uid}' detected in backup transactions at #{idx}"
            seen_uids.add(norm_uid)
        elif raw_uid:
            try:
                norm_uid = validate_uid(raw_uid)
            except Exception as e:
                return False, f"Transaction #{idx} invalid UID: {e}"
            if norm_uid in seen_uids:
                return False, f"Duplicate UID '{norm_uid}' detected in backup transactions at #{idx}"
            seen_uids.add(norm_uid)

        # String bounds validation
        try:
            validate_string_length(tx.get('person_name', ''), max_length=120, field_name=f"Tx #{idx} person_name")
            validate_string_length(tx.get('sender_name', ''), max_length=120, field_name=f"Tx #{idx} sender_name")
            validate_string_length(tx.get('recipient_name', ''), max_length=120, field_name=f"Tx #{idx} recipient_name")
            validate_string_length(tx.get('reference_number', ''), max_length=100, field_name=f"Tx #{idx} reference_number")
            validate_string_length(tx.get('category', 'General') or 'General', max_length=100, field_name=f"Tx #{idx} category")
        except Exception as e:
            return False, str(e)

    # Validate custom menu items if present
    custom_menu_items = data_dict.get("custom_menu_items", [])
    if not isinstance(custom_menu_items, list):
        return False, "'custom_menu_items' must be a list"
    for idx, dish in enumerate(custom_menu_items, 1):
        if not isinstance(dish, dict):
            return False, f"Menu item #{idx} is not a valid object"
        try:
            validate_string_length(dish.get('name', ''), max_length=100, field_name=f"Menu #{idx} name", required=True)
            parse_decimal_amount(dish.get('price'), allow_zero=False)
        except Exception as e:
            return False, f"Menu item #{idx} validation error: {e}"

    return True, "OK"

validate_json_backup = verify_backup_payload


def preview_database_import(input_path: Path = None, data_dict: dict = None, target_workspace_id: str = None) -> dict:
    """
    Dry-run preview of importing a backup: validates schema/checksum and calculates
    counts for rows to be added, updated, and skipped without modifying the database.
    """
    path = input_path or BACKUP_JSON_PATH
    if data_dict is None:
        if not path.exists():
            return {'success': False, 'error': f"Backup file not found at {path}"}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data_dict = json.load(f)
        except Exception as e:
            return {'success': False, 'error': f"Invalid JSON in backup file: {e}"}

    valid, err_msg = verify_backup_payload(data_dict)
    if not valid:
        return {'success': False, 'error': err_msg}

    version = data_dict.get("version", 1)
    transactions = data_dict.get("transactions", [])

    to_add = 0
    to_update = 0
    to_skip = 0

    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, uid, workspace_id, updated_at, deleted_at, reference_number, transaction_type, amount, transaction_date, transaction_time, person_name FROM transactions")
            existing_rows = cursor.fetchall()

            from database.queries import get_default_workspace_id
            fallback_ws = get_default_workspace_id()
            target_ws = target_workspace_id or data_dict.get('workspace_id')

            remapped_ws = {}
            for w in data_dict.get("workspaces", []):
                w_id = w.get('id')
                w_chat_id = w.get('chat_id')
                if not w_id:
                    continue
                if target_ws and str(w_id) != str(target_ws):
                    continue
                if w_chat_id is not None:
                    cursor.execute("SELECT id FROM workspaces WHERE chat_id = ? AND id != ?", (w_chat_id, w_id))
                    conflict = cursor.fetchone()
                    if conflict:
                        remapped_ws[str(w_id)] = str(conflict[0])

            if version >= 2:
                existing_by_uid = {r['uid']: dict(r) for r in existing_rows if r['uid']}
                for tx in transactions:
                    tx_uid = tx.get('uid')
                    row_ws = target_ws or tx.get('workspace_id') or fallback_ws
                    if str(row_ws) in remapped_ws:
                        row_ws = remapped_ws[str(row_ws)]
                    if not tx_uid or tx_uid not in existing_by_uid:
                        to_add += 1
                    else:
                        local_row = existing_by_uid[tx_uid]
                        if local_row.get('workspace_id') and str(local_row['workspace_id']) != str(row_ws):
                            to_skip += 1
                            continue
                        dt_inc = parse_utc_iso(tx.get('updated_at'))
                        dt_loc = parse_utc_iso(local_row.get('updated_at'))
                        inc_del = bool(tx.get('deleted_at'))
                        loc_del = bool(local_row.get('deleted_at'))

                        if dt_inc is not None and dt_loc is not None:
                            if dt_inc > dt_loc:
                                to_update += 1
                            elif dt_inc < dt_loc:
                                to_skip += 1
                            else:  # equal timestamps: tombstone wins
                                if inc_del and not loc_del:
                                    to_update += 1
                                else:
                                    to_skip += 1
                        elif dt_inc is not None and dt_loc is None:
                            to_update += 1
                        else:
                            to_skip += 1
            else:
                # v1: match live rows by non-empty reference_number or fingerprint
                live_refs = {r['reference_number'].strip() for r in existing_rows if r['deleted_at'] is None and r['reference_number']}
                live_fps = {
                    (
                        r['transaction_type'],
                        str(Decimal(str(r['amount'])).quantize(CENT)),
                        str(r['transaction_date']),
                        str(r['transaction_time'] or '').strip(),
                        str(r['person_name'] or '').strip()
                    )
                    for r in existing_rows if r['deleted_at'] is None
                }
                for tx in transactions:
                    ref = str(tx.get('reference_number') or '').strip()
                    try:
                        amt_dec = str(parse_decimal_amount(tx.get('amount', 0.0), allow_zero=False))
                    except Exception:
                        amt_dec = '0.00'
                    fp = (
                        tx.get('transaction_type'),
                        amt_dec,
                        str(tx.get('transaction_date')),
                        str(tx.get('transaction_time') or '').strip(),
                        str(tx.get('person_name') or '').strip()
                    )
                    if (ref and ref in live_refs) or (fp in live_fps):
                        to_skip += 1
                    else:
                        to_add += 1
                        if ref:
                            live_refs.add(ref)
                        live_fps.add(fp)

    return {
        'success': True,
        'to_add': to_add,
        'to_update': to_update,
        'to_skip': to_skip,
        'total': len(transactions),
        'version': version,
        'revision': data_dict.get('revision', 1),
        'exported_at': data_dict.get('exported_at', ''),
        'backup_balance': data_dict.get('balance', 0.0),
    }

def import_database_from_json(input_path: Path = None, data_dict: dict = None, allow_empty_ledger: bool = False, target_workspace_id: str = None) -> dict:
    """
    Imports transactions, custom menu items, and settings from JSON into SQLite database.
    Supports optional target_workspace_id to isolate imports to a specific tenant workspace.
    Order:
      1. Parse JSON
      2. Validate schema
      3. Verify checksum (missing or mismatched = reject)
      4. Validate every field with utils/validation
      5. Protection against destructive stale or unconfirmed empty-ledger restores.
      6. Import inside ONE connection and ONE database transaction under LEDGER_LOCK.
         Any failure rolls back everything.
      7. Per-row rules for v2: match by uid; compare parsed UTC datetimes. Newer wins,
         older ignored, equal -> tombstone wins. Newer local tombstone always beats older live backup row.
         Idempotent on re-import.
      8. v1 backups (no uid): never match by local id. Skipped if live row has same reference
         or (type, amount, date, time, person). Otherwise insert with new generated uid.
      9. Recalculate balances inside the same connection with workspace scoping.
      10. Compare recalculated balance with backup balance. On mismatch, report loudly.
    """
    path = input_path or BACKUP_JSON_PATH
    if data_dict is None:
        if not path.exists():
            logger.info(f"No backup JSON found at {path}")
            return {'success': False, 'error': f"Backup file not found at {path}"}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data_dict = json.load(f)
        except Exception as e:
            logger.error(f"Invalid JSON in backup file: {e}")
            return {'success': False, 'error': f"Invalid JSON in backup file: {e}"}

    if data_dict.get("format_version") == "workspace_v1" and not target_workspace_id:
        return {'success': False, 'error': "Workspace-scoped backup: use restore_workspace_from_json, not import_database_from_json"}

    # Steps 2, 3, 4: Validate schema, checksum, and all fields
    valid, err_msg = verify_backup_payload(data_dict)
    if not valid:
        logger.error(f"Backup verification rejected: {err_msg}")
        return {'success': False, 'error': err_msg}

    transactions = data_dict.get("transactions", [])
    settings = data_dict.get("settings", {})
    custom_menu_items = data_dict.get("custom_menu_items", [])
    version = data_dict.get("version", 1)

    from database.queries import get_default_workspace_id
    fallback_ws = get_default_workspace_id()
    target_ws = target_workspace_id or data_dict.get('workspace_id')

    with LEDGER_LOCK:
        try:
            with get_db_connection() as conn:
                cursor = conn.cursor()

                # Step 4a: Detect workspace remappings on chat_id collision before processing rows
                remapped_ws = {}
                for w in data_dict.get("workspaces", []):
                    w_id = w.get('id')
                    w_chat_id = w.get('chat_id')
                    if not w_id:
                        continue
                    if target_ws and str(w_id) != str(target_ws):
                        continue
                    if w_chat_id is not None:
                        cursor.execute("SELECT id FROM workspaces WHERE chat_id = ? AND id != ?", (w_chat_id, w_id))
                        conflict = cursor.fetchone()
                        if conflict:
                            local_id = str(conflict[0])
                            remapped_ws[str(w_id)] = local_id
                            logger.warning(
                                f"Workspace chat_id collision: incoming workspace {w_id} has chat_id {w_chat_id} "
                                f"which belongs to local workspace {local_id}. Remapping incoming transactions to {local_id}."
                            )

                # Step 5: Destructive empty-backup protection & revision check
                cursor.execute("SELECT value FROM settings WHERE key = 'backup_revision'")
                rev_row = cursor.fetchone()
                local_rev = int(rev_row['value']) if rev_row and rev_row['value'] and str(rev_row['value']).isdigit() else 1
                inc_rev = int(data_dict.get('revision', 1))

                if target_ws:
                    cursor.execute(
                        "SELECT COUNT(*) FROM transactions WHERE deleted_at IS NULL AND (workspace_id = ? OR (workspace_id IS NULL AND ? = ?))",
                        (target_ws, target_ws, fallback_ws)
                    )
                else:
                    cursor.execute("SELECT COUNT(*) FROM transactions WHERE deleted_at IS NULL")
                local_live_count = cursor.fetchone()[0]

                is_empty_backup = bool(data_dict.get('empty_ledger') or len(transactions) == 0)

                if is_empty_backup and local_live_count > 0:
                    if inc_rev <= local_rev:
                        logger.warning(f"Stale or equal-revision empty backup rejected (inc_rev={inc_rev} <= local_rev={local_rev})")
                        raise RestoreAborted(
                            f"Empty backup rejected: incoming revision {inc_rev} ≤ local revision {local_rev}. "
                            "This looks like a stale or same-database re-import. "
                            "Explicit owner confirmation required (allow_empty_ledger=True)."
                        )
                    if not allow_empty_ledger:
                        logger.warning("Empty backup restore over live rows attempted without allow_empty_ledger=True")
                        raise RestoreAborted("Restoring an empty backup over live transactions requires explicit owner confirmation.")

                # Fix 5: Existing transaction lookup must be unscoped to prevent cross-tenant UID constraint failures
                cursor.execute("SELECT id, uid, workspace_id, updated_at, deleted_at, reference_number, transaction_type, amount, transaction_date, transaction_time, person_name FROM transactions")
                existing_rows = cursor.fetchall()
                existing_by_uid = {r['uid']: dict(r) for r in existing_rows if r['uid']}

                inserted_count = 0
                updated_count = 0
                skipped_count = 0

                if version >= 2:
                    now_utc = utc_now_iso()
                    if is_empty_backup:
                        if target_ws:
                            cursor.execute(
                                "UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE deleted_at IS NULL AND (workspace_id = ? OR (workspace_id IS NULL AND ? = ?))",
                                (now_utc, now_utc, target_ws, target_ws, fallback_ws)
                            )
                        else:
                            cursor.execute("UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE deleted_at IS NULL", (now_utc, now_utc))
                    for tx in transactions:
                        tx_uid = tx['uid']
                        amt_dec = parse_decimal_amount(tx.get('amount'), allow_zero=False)
                        amt_val = float(amt_dec)
                        tt_val = validate_transaction_type(tx.get('transaction_type'))
                        p_name = validate_string_length(tx.get('person_name', ''), max_length=120)
                        s_name = validate_string_length(tx.get('sender_name', ''), max_length=120)
                        r_name = validate_string_length(tx.get('recipient_name', ''), max_length=120)
                        ref_no = validate_string_length(tx.get('reference_number', ''), max_length=100)
                        cat_val = validate_string_length(tx.get('category', 'General'), max_length=100) or 'General'

                        try:
                            bal_before = float(parse_decimal_amount(tx.get('balance_before', 0.0), allow_zero=True, allow_negative=True))
                        except Exception:
                            bal_before = 0.0
                        try:
                            bal_after = float(parse_decimal_amount(tx.get('balance_after', 0.0), allow_zero=True, allow_negative=True))
                        except Exception:
                            bal_after = 0.0

                        occurred_at = tx.get('occurred_at') or build_occurred_at(tx.get('transaction_date'), tx.get('transaction_time'))
                        created_at = tx.get('created_at') or utc_now_iso()
                        incoming_updated = tx.get('updated_at') or utc_now_iso()
                        row_ws = target_ws or tx.get('workspace_id') or fallback_ws
                        if str(row_ws) in remapped_ws:
                            row_ws = remapped_ws[str(row_ws)]

                        if tx_uid not in existing_by_uid:
                            cursor.execute('''
                                INSERT INTO transactions (
                                    transaction_type, amount, person_name, sender_name, recipient_name,
                                    upi_id, phone_number, transaction_date, transaction_time, reference_number,
                                    transaction_id, payment_app, bank_name, bank_account, payment_status,
                                    category, balance_before, balance_after, ocr_text, original_image_path,
                                    proof_image_path, proof_file_id, proof_blob_name, proof_uploaded_at,
                                    telegram_message_id, telegram_chat_id, telegram_user_id, uid, workspace_id, occurred_at, deleted_at, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ''', (
                                tt_val, amt_val, p_name, s_name, r_name,
                                tx.get('upi_id', ''), tx.get('phone_number', ''), tx.get('transaction_date'),
                                tx.get('transaction_time', ''), ref_no, tx.get('transaction_id', ''),
                                tx.get('payment_app', ''), tx.get('bank_name', ''), tx.get('bank_account', ''),
                                tx.get('payment_status', 'SUCCESS'), cat_val, bal_before, bal_after,
                                tx.get('ocr_text', ''), tx.get('original_image_path', ''),
                                tx.get('proof_image_path', ''), tx.get('proof_file_id', ''),
                                tx.get('proof_blob_name', ''), tx.get('proof_uploaded_at'),
                                str(tx.get('telegram_message_id', '')), str(tx.get('telegram_chat_id', '')),
                                tx.get('telegram_user_id'),
                                tx_uid, row_ws, occurred_at, tx.get('deleted_at'), created_at, incoming_updated
                            ))
                            inserted_count += 1
                            existing_by_uid[tx_uid] = {
                                'id': cursor.lastrowid,
                                'uid': tx_uid,
                                'updated_at': incoming_updated,
                                'deleted_at': tx.get('deleted_at'),
                                'workspace_id': row_ws
                            }
                        else:
                            local_row = existing_by_uid[tx_uid]
                            if local_row.get('workspace_id') and str(local_row['workspace_id']) != str(row_ws):
                                # Never overwrite or adopt another tenant's row on UID collision
                                logger.warning(
                                    f"Cross-workspace UID collision skipped: UID {tx_uid} belongs to workspace "
                                    f"{local_row.get('workspace_id')}, incoming record target is {row_ws}."
                                )
                                skipped_count += 1
                                continue
                            dt_inc = parse_utc_iso(incoming_updated)
                            dt_loc = parse_utc_iso(local_row.get('updated_at'))
                            inc_del = bool(tx.get('deleted_at'))
                            loc_del = bool(local_row.get('deleted_at'))

                            apply_incoming = False
                            if dt_inc is not None and dt_loc is not None:
                                if dt_inc > dt_loc:
                                    apply_incoming = True
                                elif dt_inc < dt_loc:
                                    apply_incoming = False
                                else:  # equal timestamps: tombstone wins
                                    if inc_del and not loc_del:
                                        apply_incoming = True
                                    else:
                                        apply_incoming = False
                            elif dt_inc is not None and dt_loc is None:
                                apply_incoming = True
                            else:
                                apply_incoming = False

                            if apply_incoming:
                                db_id = local_row['id']
                                cursor.execute('''
                                    UPDATE transactions SET
                                        transaction_type = ?, amount = ?, person_name = ?, sender_name = ?,
                                        recipient_name = ?, upi_id = ?, phone_number = ?, transaction_date = ?,
                                        transaction_time = ?, reference_number = ?, transaction_id = ?,
                                        payment_app = ?, bank_name = ?, bank_account = ?, payment_status = ?,
                                        category = ?, balance_before = ?, balance_after = ?, ocr_text = ?,
                                        original_image_path = ?, proof_image_path = ?, proof_file_id = ?,
                                        proof_blob_name = ?, proof_uploaded_at = ?,
                                        telegram_message_id = ?, telegram_chat_id = ?,
                                        telegram_user_id = ?, occurred_at = ?, deleted_at = ?, updated_at = ?, workspace_id = ?
                                    WHERE id = ?
                                ''', (
                                    tt_val, amt_val, p_name, s_name, r_name,
                                    tx.get('upi_id', ''), tx.get('phone_number', ''), tx.get('transaction_date'),
                                    tx.get('transaction_time', ''), ref_no, tx.get('transaction_id', ''),
                                    tx.get('payment_app', ''), tx.get('bank_name', ''), tx.get('bank_account', ''),
                                    tx.get('payment_status', 'SUCCESS'), cat_val, bal_before, bal_after,
                                    tx.get('ocr_text', ''), tx.get('original_image_path', ''),
                                    tx.get('proof_image_path', ''), tx.get('proof_file_id', ''),
                                    tx.get('proof_blob_name', ''), tx.get('proof_uploaded_at'),
                                    str(tx.get('telegram_message_id', '')), str(tx.get('telegram_chat_id', '')),
                                    tx.get('telegram_user_id'),
                                    occurred_at, tx.get('deleted_at'), incoming_updated, row_ws, db_id
                                ))
                                updated_count += 1
                                local_row['updated_at'] = incoming_updated
                                local_row['deleted_at'] = tx.get('deleted_at')
                                local_row['workspace_id'] = row_ws
                            else:
                                skipped_count += 1
                else:
                    # v1 backup (no uid): never match by local id.
                    live_refs = {r['reference_number'].strip() for r in existing_rows if r['deleted_at'] is None and r['reference_number']}
                    live_fps = {
                        (
                            r['transaction_type'],
                            str(Decimal(str(r['amount'])).quantize(CENT)),
                            str(r['transaction_date']),
                            str(r['transaction_time'] or '').strip(),
                            str(r['person_name'] or '').strip()
                        )
                        for r in existing_rows if r['deleted_at'] is None
                    }

                    for tx in transactions:
                        amt_dec = parse_decimal_amount(tx.get('amount'), allow_zero=False)
                        amt_val = float(amt_dec)
                        tt_val = validate_transaction_type(tx.get('transaction_type'))
                        ref_no = validate_string_length(tx.get('reference_number', ''), max_length=100)
                        p_name = validate_string_length(tx.get('person_name', ''), max_length=120)
                        s_name = validate_string_length(tx.get('sender_name', ''), max_length=120)
                        r_name = validate_string_length(tx.get('recipient_name', ''), max_length=120)
                        cat_val = validate_string_length(tx.get('category', 'General'), max_length=100) or 'General'
                        row_ws = target_ws or tx.get('workspace_id') or fallback_ws
                        if str(row_ws) in remapped_ws:
                            row_ws = remapped_ws[str(row_ws)]

                        fp = (
                            tt_val,
                            str(amt_dec),
                            str(tx.get('transaction_date')),
                            str(tx.get('transaction_time') or '').strip(),
                            p_name
                        )
                        if (ref_no and ref_no in live_refs) or (fp in live_fps):
                            skipped_count += 1
                        else:
                            new_uid = uuid.uuid4().hex
                            now_utc = utc_now_iso()
                            occurred_at = build_occurred_at(tx.get('transaction_date'), tx.get('transaction_time'))
                            cursor.execute('''
                                INSERT INTO transactions (
                                    transaction_type, amount, person_name, sender_name, recipient_name,
                                    upi_id, phone_number, transaction_date, transaction_time, reference_number,
                                    transaction_id, payment_app, bank_name, bank_account, payment_status,
                                    category, balance_before, balance_after, ocr_text, original_image_path,
                                    telegram_message_id, telegram_chat_id, uid, workspace_id, occurred_at, deleted_at, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ''', (
                                tt_val, amt_val, p_name, s_name, r_name,
                                tx.get('upi_id', ''), tx.get('phone_number', ''), tx.get('transaction_date'),
                                tx.get('transaction_time', ''), ref_no, tx.get('transaction_id', ''),
                                tx.get('payment_app', ''), tx.get('bank_name', ''), tx.get('bank_account', ''),
                                tx.get('payment_status', 'SUCCESS'), cat_val, 0.0, 0.0,
                                tx.get('ocr_text', ''), tx.get('original_image_path', ''),
                                str(tx.get('telegram_message_id', '')), str(tx.get('telegram_chat_id', '')),
                                new_uid, row_ws, occurred_at, None, now_utc, now_utc
                            ))
                            inserted_count += 1
                            if ref_no:
                                live_refs.add(ref_no)
                            live_fps.add(fp)

                    logger.info(f"v1 backup import: {inserted_count} added, {skipped_count} skipped.")

                # Restore custom cafeteria menu dishes
                for dish in custom_menu_items:
                    dish_name = validate_string_length(dish.get('name', ''), max_length=100, field_name="Dish name", required=True)
                    dish_price = float(parse_decimal_amount(dish.get('price', 0.0), allow_zero=False))
                    dish_cat = validate_string_length(dish.get('category', 'Snacks & Tea'), max_length=50) or "Snacks & Tea"
                    menu_ws = target_ws or dish.get('workspace_id') or fallback_ws
                    if str(menu_ws) in remapped_ws:
                        menu_ws = remapped_ws[str(menu_ws)]
                    cursor.execute("""
                        SELECT id FROM custom_menu_items
                        WHERE (workspace_id = ? OR (workspace_id IS NULL AND ? IS NULL))
                          AND lower(name) = lower(?)
                    """, (menu_ws, menu_ws, dish_name.strip()))
                    existing_dish = cursor.fetchone()
                    if existing_dish:
                        dish_row_id = existing_dish[0]
                        cursor.execute("""
                            UPDATE custom_menu_items
                            SET price = ?, category = ?, is_veg = ?, workspace_id = ?
                            WHERE id = ?
                        """, (dish_price, dish_cat, int(dish.get('is_veg', 1)), menu_ws, dish_row_id))
                    else:
                        cursor.execute("""
                            INSERT INTO custom_menu_items (name, price, category, is_veg, workspace_id)
                            VALUES (?, ?, ?, ?, ?)
                        """, (dish_name, dish_price, dish_cat, int(dish.get('is_veg', 1)), menu_ws))

                # Restore settings
                now_utc = utc_now_iso()
                for k, v in settings.items():
                    if k in ('initial_balance', 'monthly_budget'):
                        try:
                            v = str(float(parse_decimal_amount(v, allow_zero=True)))
                            if target_ws:
                                cursor.execute("""
                                    INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at)
                                    VALUES (?, ?, ?, ?)
                                """, (target_ws, k, str(v), now_utc))
                            else:
                                cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
                        except Exception:
                            pass
                    elif k == 'default_workspace_id':
                        if not target_ws:
                            candidate_ws_id = remapped_ws.get(str(v), str(v))
                            cursor.execute("SELECT id FROM workspaces WHERE id = ? AND is_active = 1", (candidate_ws_id,))
                            if cursor.fetchone():
                                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)", (candidate_ws_id, now_utc))
                            else:
                                logger.warning(f"Backup default_workspace_id {v} does not exist in local active workspaces. Keeping existing local default_workspace_id.")
                    elif k == 'database_id':
                        # Fix 2: Never overwrite local database_id with backup payload
                        pass

                # Restore workspaces, members, and workspace_settings if present
                for w in data_dict.get("workspaces", []):
                    w_id = w.get('id')
                    if not w_id:
                        continue
                    if str(w_id) in remapped_ws:
                        # Collision was detected and transactions remapped; skip duplicate workspace row
                        continue
                    if target_ws and str(w_id) != str(target_ws):
                        continue
                    w_chat_id = w.get('chat_id')
                    if w_chat_id is not None:
                        cursor.execute("SELECT id FROM workspaces WHERE chat_id = ? AND id != ?", (w_chat_id, w_id))
                        conflict = cursor.fetchone()
                        if conflict:
                            err_msg = f"Restore aborted: chat_id {w_chat_id} is claimed by workspace {conflict[0]}"
                            logger.error(err_msg)
                            raise RestoreAborted(err_msg)

                    cursor.execute("""
                        INSERT INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            chat_id = excluded.chat_id,
                            chat_type = excluded.chat_type,
                            title = excluded.title,
                            is_active = excluded.is_active,
                            updated_at = excluded.updated_at
                    """, (w_id, w_chat_id, w.get('chat_type', 'group'), w.get('title', 'Workspace'), w.get('is_active', 1), w.get('created_at', now_utc), w.get('updated_at', now_utc)))

                from config import is_restricted_user
                for m in data_dict.get("workspace_members", []):
                    m_ws = remapped_ws.get(str(m.get('workspace_id')), m.get('workspace_id'))
                    if target_ws and str(m_ws) != str(target_ws):
                        continue
                    m_role = 'member' if (is_restricted_user(m.get('telegram_user_id', 0), workspace_id=m_ws) and m.get('role') == 'owner') else m.get('role', 'member')
                    cursor.execute("""
                        INSERT OR REPLACE INTO workspace_members (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (m_ws, m.get('telegram_user_id'), m.get('username', ''), m.get('display_name', ''), m_role, m.get('is_active', 1), m.get('joined_at', now_utc), m.get('updated_at', now_utc)))

                for ws in data_dict.get("workspace_settings", []):
                    ws_ws = remapped_ws.get(str(ws.get('workspace_id')), ws.get('workspace_id'))
                    if target_ws and str(ws_ws) != str(target_ws):
                        continue
                    cursor.execute("""
                        INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at)
                        VALUES (?, ?, ?, ?)
                    """, (ws_ws, ws.get('key'), ws.get('value'), ws.get('updated_at', now_utc)))

                # Restore recurring payments if present
                for rp in data_dict.get("recurring_payments", []):
                    rp_ws = target_ws or rp.get('workspace_id') or fallback_ws
                    if str(rp_ws) in remapped_ws:
                        rp_ws = remapped_ws[str(rp_ws)]
                    if target_ws and str(rp_ws) != str(target_ws):
                        continue
                    payee_name = rp.get('payee_name') or rp.get('title') or rp.get('payee') or 'Subscription'
                    cursor.execute("""
                        INSERT OR IGNORE INTO recurring_payments (
                            workspace_id, payee_name, amount, category, transaction_type,
                            frequency, interval_value, start_date, next_due_date, last_paid_date,
                            reminder_days_before, auto_log, status, notes, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        str(rp_ws), payee_name, rp.get('amount', 0.0), rp.get('category') or 'Bills & Utilities',
                        rp.get('transaction_type', 'SENT'), rp.get('frequency', 'MONTHLY'),
                        rp.get('interval_value', 1), rp.get('start_date'), rp.get('next_due_date'),
                        rp.get('last_paid_date'), rp.get('reminder_days_before', rp.get('reminder_days', 1)),
                        rp.get('auto_log', 0), rp.get('status', 'ACTIVE'), rp.get('notes') or rp.get('end_date'),
                        rp.get('created_at') or now_utc, rp.get('updated_at') or now_utc
                    ))

                # Restore monthly reviews if present
                for mr in data_dict.get("monthly_reviews", []):
                    mr_ws = target_ws or mr.get('workspace_id') or fallback_ws
                    if str(mr_ws) in remapped_ws:
                        mr_ws = remapped_ws[str(mr_ws)]
                    if target_ws and str(mr_ws) != str(target_ws):
                        continue
                    cursor.execute("""
                        INSERT OR REPLACE INTO monthly_reviews (
                            workspace_id, year, month, total_income, total_expense, net_savings,
                            savings_rate_pct, top_category, top_category_amount, top_payee,
                            top_payee_amount, max_transaction_id, max_transaction_amount,
                            budget_allocated, budget_spent_pct, is_closed, reviewed_at,
                            notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        str(mr_ws), mr['year'], mr['month'], mr['total_income'],
                        mr['total_expense'], mr['net_savings'], mr['savings_rate_pct'],
                        mr.get('top_category'), mr.get('top_category_amount'),
                        mr.get('top_payee'), mr.get('top_payee_amount'),
                        mr.get('max_transaction_id'), mr.get('max_transaction_amount'),
                        mr.get('budget_allocated'), mr.get('budget_spent_pct'),
                        mr.get('is_closed', 1), mr.get('reviewed_at') or now_utc,
                        mr.get('notes'), mr.get('created_at') or now_utc
                    ))

                # Step 8: Recalculate balance chain over live rows inside the same connection for all touched workspaces
                from services.balance_service import recalculate_in_connection
                touched_workspaces = set()
                if target_ws:
                    touched_workspaces.add(target_ws)
                else:
                    cursor.execute("SELECT DISTINCT workspace_id FROM transactions WHERE workspace_id IS NOT NULL")
                    for r in cursor.fetchall():
                        if r[0]:
                            touched_workspaces.add(str(r[0]))
                    # Check updated default_workspace_id from settings or backup
                    cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
                    cur_def_row = cursor.fetchone()
                    active_default_ws = str(cur_def_row['value']) if cur_def_row and cur_def_row['value'] else fallback_ws
                    if active_default_ws:
                        touched_workspaces.add(active_default_ws)

                for ws in list(touched_workspaces):
                    cursor.execute("SELECT 1 FROM workspaces WHERE id = ?", (ws,))
                    if not cursor.fetchone():
                        logger.warning(f"Skipping balance recalculation for workspace {ws} (not present in workspaces table).")
                        continue
                    recalculate_in_connection(conn, workspace_id=ws)

                effective_ws = target_ws or (active_default_ws if 'active_default_ws' in locals() else fallback_ws)
                cursor.execute("SELECT 1 FROM workspaces WHERE id = ?", (effective_ws,))
                if not cursor.fetchone():
                    cursor.execute("SELECT id FROM workspaces WHERE is_active = 1 LIMIT 1")
                    first_ws = cursor.fetchone()
                    effective_ws = first_ws['id'] if first_ws else None

                derived_bal = recalculate_in_connection(conn, workspace_id=effective_ws) if effective_ws else 0.0

                # Step 9: Compare recalculated balance with backup's balance
                stored_bal = data_dict.get('balance')
                balance_match = True
                balance_discrepancy = 0.0
                stored_dec = None
                derived_dec = Decimal(str(derived_bal)).quantize(CENT)

                if stored_bal is not None:
                    try:
                        stored_dec = Decimal(str(stored_bal)).quantize(CENT)
                        if stored_dec != derived_dec:
                            balance_match = False
                            balance_discrepancy = float(derived_dec - stored_dec)
                            logger.error(
                                f"⚠️ BALANCE MISMATCH AFTER RESTORE: Recalculated balance is ₹{derived_dec} "
                                f"but backup stated ₹{stored_dec} (discrepancy: ₹{balance_discrepancy})!"
                            )
                    except Exception as b_err:
                        logger.warning(f"Could not parse backup balance for comparison: {b_err}")

                now_utc = utc_now_iso()
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('database_initialized', '1', ?)", (now_utc,))
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backup_blocked', '0', ?)", (now_utc,))
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('is_dirty', '1', ?)", (now_utc,))

                # Advance revision
                cursor.execute("SELECT value FROM settings WHERE key = 'backup_revision'")
                rev_row = cursor.fetchone()
                local_rev = int(rev_row['value']) if rev_row and rev_row['value'] and str(rev_row['value']).isdigit() else 1
                backup_rev = int(data_dict.get('revision', 1))
                final_rev = max(local_rev, backup_rev)
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backup_revision', ?, ?)", (str(final_rev), now_utc))

                # Post-restore reconciliation of orphaned transactions
                cursor.execute("""
                    SELECT id, telegram_chat_id, telegram_user_id, workspace_id
                    FROM transactions
                    WHERE workspace_id IS NULL OR workspace_id NOT IN (SELECT id FROM workspaces WHERE is_active = 1)
                """)
                orphaned_txs = cursor.fetchall()
                if orphaned_txs:
                    import config
                    owner_id_str = str(getattr(config, "TELEGRAM_USER_ID", "")).strip()
                    for otx in orphaned_txs:
                        otx_id = otx['id']
                        t_chat = str(otx['telegram_chat_id'] or '').strip()
                        t_user = str(otx['telegram_user_id'] or '').strip()
                        new_ws = None
                        if t_chat:
                            cursor.execute("SELECT id FROM workspaces WHERE chat_id = ? AND is_active = 1 LIMIT 1", (t_chat,))
                            c_ws = cursor.fetchone()
                            if c_ws:
                                new_ws = c_ws[0]
                        if not new_ws and t_user == owner_id_str:
                            new_ws = fallback_ws
                        if not new_ws and t_user:
                            cursor.execute("SELECT id FROM workspaces WHERE chat_id = ? AND is_active = 1 LIMIT 1", (t_user,))
                            u_ws = cursor.fetchone()
                            if u_ws:
                                new_ws = u_ws[0]
                        if new_ws:
                            cursor.execute("UPDATE transactions SET workspace_id = ? WHERE id = ?", (new_ws, otx_id))
                            logger.info(f"Reconciled orphaned transaction {otx_id} to workspace {new_ws}")
                        else:
                            logger.error(f"Orphaned transaction {otx_id} could not be reconciled (chat={t_chat}, user={t_user}, current_ws={otx['workspace_id']})")

                conn.commit()

            logger.info(f"Imported database from JSON: {inserted_count} inserted, {updated_count} updated, {skipped_count} skipped (workspace={target_ws}).")
            return {
                'success': True,
                'inserted': inserted_count,
                'updated': updated_count,
                'skipped': skipped_count,
                'total': len(transactions),
                'balance_match': balance_match,
                'derived_balance': float(derived_dec),
                'backup_balance': float(stored_dec) if stored_dec is not None else None,
                'balance_discrepancy': balance_discrepancy,
                'workspace_id': target_ws
            }
        except RestoreAborted as e:
            logger.error(f"Restore aborted: {e}")
            return {'success': False, 'error': str(e)}
        except Exception as e:
            logger.error(f"Error importing database from JSON (rolled back): {e}", exc_info=True)
            return {'success': False, 'error': str(e)}

def record_confirmed_backup(timestamp_iso: str = None, revision: int = None) -> str:
    """Records the timestamp of a confirmed backup upload in the settings table and clears dirty state."""
    from utils.dates import utc_now_iso
    ts = timestamp_iso or utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_confirmed_backup_at', ?, ?)",
                (ts, ts)
            )
            cursor.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('is_dirty', '0', ?)",
                (ts,)
            )
            if revision is not None:
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_backup_ok_revision', ?, ?)",
                    (str(revision), ts)
                )
            else:
                cursor.execute("SELECT value FROM settings WHERE key = 'backup_revision'")
                r_row = cursor.fetchone()
                if r_row and r_row['value']:
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_backup_ok_revision', ?, ?)",
                        (str(r_row['value']), ts)
                    )
            conn.commit()
    logger.info(f"Recorded confirmed backup upload timestamp: {ts}")
    return ts

def mark_dirty():
    """Marks database dirty in settings table."""
    try:
        now_utc = utc_now_iso()
        with LEDGER_LOCK:
            with get_db_connection() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('is_dirty', '1', ?)",
                    (now_utc,)
                )
                conn.commit()
    except Exception as e:
        logger.debug(f"Notice marking dirty: {e}")

async def backup_to_telegram(bot, chat_id: str = None, timeout: float = 20.0, force: bool = False) -> bool:
    """
    Exports current database to JSON (Format v2) and uploads it to Telegram as a pinned backup document.
    Never uploads if database contains 0 transactions (including tombstones).
    Refuses upload if local revision is lower than newest cloud revision.
    Rotates backup messages retaining the last 7; older ones are removed/unpinned only after upload confirmation.
    Awaits cloud backup with configurable timeout (default 20s).
    """
    async def _do_backup() -> bool:
        target_chat = chat_id or TELEGRAM_GROUP_ID or TELEGRAM_USER_ID
        if not target_chat or not bot:
            logger.warning("No Telegram chat or bot available for cloud backup.")
            mark_dirty()
            return False

        # Blocked rule: if backup_blocked is true, never upload
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = 'backup_blocked'")
            b_row = cursor.fetchone()
            if b_row and str(b_row['value']).lower() in ('1', 'true'):
                logger.warning("Backup blocked: database is in backup_blocked state pending restore or first transaction.")
                return False
            
        with EXPORT_LOCK:
            data = export_database_to_json()

        if not data or not BACKUP_JSON_PATH.exists():
            logger.warning("No valid backup data generated or backup file missing.")
            mark_dirty()
            return False
            
        tx_count = data.get("transaction_count", 0)
        live_count = data.get("live_count", 0)
        rev = data.get("revision", 1)

        # Check if backup is blocked or database is uninitialized
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = 'backup_blocked'")
            b_row = cursor.fetchone()
            if b_row and b_row['value'] in ('1', 'true', 'True') and not force:
                logger.warning("Refusing cloud backup: database backup is blocked (backup_blocked=1).")
                return False
            cursor.execute("SELECT value FROM settings WHERE key = 'database_initialized'")
            i_row = cursor.fetchone()
            is_init = bool(i_row and i_row['value'] in ('1', 'true', 'True'))

        if not is_init and tx_count == 0 and not force:
            logger.warning("Empty rule enforced: database is uninitialized with 0 transactions. Refusing cloud backup.")
            return False

        # Cloud revision check: refuse if local revision is lower than newest cloud revision
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = 'last_backup_ok_revision'")
            row = cursor.fetchone()
            last_ok_rev = int(row['value']) if row and row['value'] and str(row['value']).isdigit() else 0

        if rev < last_ok_rev:
            logger.warning(f"Refusing to upload backup: local revision ({rev}) is lower than last confirmed cloud revision ({last_ok_rev}).")
            return False

        try:
            chat = await bot.get_chat(chat_id=target_chat)
            pinned = getattr(chat, 'pinned_message', None)
            if pinned and pinned.caption:
                m = re.search(r"Rev\s+(\d+)", pinned.caption)
                if m:
                    cloud_rev = int(m.group(1))
                    if rev < cloud_rev:
                        logger.warning(f"Refusing to upload backup: local revision ({rev}) is lower than cloud revision ({cloud_rev}).")
                        return False
        except Exception as chat_err:
            logger.debug(f"Notice inspecting cloud chat pinned revision: {chat_err}")

        ledger_status = "live" if live_count > 0 else "empty active ledger"
        caption = f"#PAYMENT_TRACKER_BACKUP_V2 ☁️ Auto-Backup Rev {rev} ({tx_count} records, {live_count} {ledger_status})"

        is_group = str(target_chat).startswith('-')
        group_ws = None
        if is_group:
            try:
                from database.queries import get_workspace_by_chat_id
                group_ws = get_workspace_by_chat_id(int(target_chat))
            except Exception:
                group_ws = None

        if is_group:
            # Group chats MUST receive strictly workspace-scoped JSON backups.
            # Full database backup (all tenants) must NEVER be uploaded to group chats.
            if not group_ws:
                logger.warning(
                    f"Refusing to upload full database backup to unmapped group chat {target_chat}. "
                    "Full database backups are restricted to owner private DM."
                )
                if TELEGRAM_USER_ID and str(target_chat) != str(TELEGRAM_USER_ID):
                    logger.info(f"Redirecting full database backup to owner private DM ({TELEGRAM_USER_ID}).")
                    target_chat = TELEGRAM_USER_ID
                    upload_path = BACKUP_JSON_PATH
                    upload_filename = "payment_tracker_backup.json"
                else:
                    return False
            else:
                ws_backup_path = DATA_DIR / f"payment_tracker_backup_{group_ws.id}.json"
                ws_data = export_workspace_backup(group_ws.id, output_path=ws_backup_path)
                if not (ws_data and ws_backup_path.exists()):
                    logger.warning(
                        f"Failed to export workspace-scoped backup for group {target_chat} (workspace {group_ws.id}). "
                        "Refusing full database fallback."
                    )
                    if TELEGRAM_USER_ID and str(target_chat) != str(TELEGRAM_USER_ID):
                        logger.info(f"Redirecting full database backup to owner private DM ({TELEGRAM_USER_ID}).")
                        target_chat = TELEGRAM_USER_ID
                        upload_path = BACKUP_JSON_PATH
                        upload_filename = "payment_tracker_backup.json"
                    else:
                        return False
                else:
                    upload_path = ws_backup_path
                    upload_filename = f"payment_tracker_{group_ws.title.replace(' ', '_')}_backup.json"
        else:
            upload_path = BACKUP_JSON_PATH
            upload_filename = "payment_tracker_backup.json"

        with open(upload_path, 'rb') as doc_file:
            msg = await bot.send_document(
                chat_id=target_chat,
                document=doc_file,
                filename=upload_filename,
                caption=caption,
                disable_notification=True
            )
            
        # Pin new message in target chat (group or DM)
        try:
            await bot.pin_chat_message(
                chat_id=target_chat,
                message_id=msg.message_id,
                disable_notification=True
            )
        except Exception as pin_err:
            logger.debug(f"Notice pinning new backup message in {target_chat}: {pin_err}")

        # In addition, if target_chat was a group, always mirror and pin to owner's private chat (where pin always succeeds)
        if TELEGRAM_USER_ID and str(target_chat) != str(TELEGRAM_USER_ID) and str(target_chat).startswith('-'):
            try:
                with open(BACKUP_JSON_PATH, 'rb') as owner_doc:
                    owner_msg = await bot.send_document(
                        chat_id=TELEGRAM_USER_ID,
                        document=owner_doc,
                        filename="payment_tracker_backup.json",
                        caption=caption,
                        disable_notification=True
                    )
                await bot.pin_chat_message(
                    chat_id=TELEGRAM_USER_ID,
                    message_id=owner_msg.message_id,
                    disable_notification=True
                )
                logger.info(f"Mirrored and pinned backup to bot owner private DM ({TELEGRAM_USER_ID}).")
            except Exception as owner_pin_err:
                logger.debug(f"Notice mirroring backup to owner DM: {owner_pin_err}")

        # Rotate backup messages: retain last 7 message IDs
        to_prune = []
        now_utc = utc_now_iso()
        with LEDGER_LOCK:
            with get_db_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT value FROM settings WHERE key = 'telegram_backup_message_ids'")
                row = cursor.fetchone()
                try:
                    msg_ids = json.loads(row['value']) if row and row['value'] else []
                except Exception:
                    msg_ids = []
                if not isinstance(msg_ids, list):
                    msg_ids = []

                msg_ids.append(msg.message_id)
                if len(msg_ids) > 7:
                    to_prune = msg_ids[:-7]
                    msg_ids = msg_ids[-7:]

                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('telegram_backup_message_ids', ?, ?)",
                    (json.dumps(msg_ids), now_utc)
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_telegram_backup_at', ?, ?)",
                    (now_utc, now_utc)
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_confirmed_backup_at', ?, ?)",
                    (now_utc, now_utc)
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('last_backup_ok_revision', ?, ?)",
                    (str(rev), now_utc)
                )
                cursor.execute("SELECT value FROM settings WHERE key = 'backup_revision'")
                curr_rev_row = cursor.fetchone()
                curr_rev = int(curr_rev_row['value']) if curr_rev_row and curr_rev_row['value'] and str(curr_rev_row['value']).isdigit() else rev
                if curr_rev <= rev:
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('is_dirty', '0', ?)",
                        (now_utc,)
                    )
                else:
                    logger.info(f"Database mutated during backup upload (rev {rev} -> {curr_rev}). Retaining is_dirty=1.")
                conn.commit()

        # Remove or unpin older backup messages only after confirmed upload
        for old_id in to_prune:
            try:
                await bot.delete_message(chat_id=target_chat, message_id=old_id)
            except Exception:
                try:
                    await bot.unpin_chat_message(chat_id=target_chat, message_id=old_id)
                except Exception:
                    pass

        logger.info(f"Successfully backed up database (v2, rev {rev}) to Telegram cloud.")
        return True

    try:
        return await asyncio.wait_for(_do_backup(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning(f"Telegram backup timed out after {timeout} seconds.")
        mark_dirty()
        return False
    except Exception as e:
        logger.error(f"Failed to backup database to Telegram: {e}", exc_info=True)
        mark_dirty()
        return False

def restore_local_fallback_if_valid() -> bool:
    """Restores from local BACKUP_JSON_PATH or seed_backup.json only if its checksum and schema are valid."""
    from config import BASE_DIR
    candidates = [
        BACKUP_JSON_PATH,
        DATA_DIR / 'seed_backup.json',
        BASE_DIR / 'data' / 'seed_backup.json',
        BASE_DIR / 'seed_backup.json',
    ]
    for cand in candidates:
        if cand.exists():
            try:
                with open(cand, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                valid, err = verify_backup_payload(data)
                if not valid:
                    logger.warning(f"Local backup JSON fallback {cand} rejected: checksum or schema invalid ({err})")
                    continue
                res = import_database_from_json(data_dict=data)
                if res.get('success'):
                    logger.info(f"Restored database successfully from local backup file: {cand}")
                    return True
                else:
                    logger.warning(f"Local backup import from {cand} returned failure: {res.get('error')}")
            except Exception as e:
                logger.warning(f"Error reading local backup fallback from {cand}: {e}")
    return False

class TelegramRestoreResult:
    """
    Result object returned by restore_from_telegram.
    Implements __bool__ and __eq__ so it can be evaluated as a bool for backward compatibility,
    while preserving .success, .found, and .error details.
    """
    def __init__(self, success: bool, found: bool = False, error: Optional[str] = None):
        self.success = bool(success)
        self.found = bool(found)
        self.error = str(error) if error else None

    def __bool__(self) -> bool:
        return self.success

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, bool):
            return self.success == other
        if isinstance(other, TelegramRestoreResult):
            return self.success == other.success and self.found == other.found and self.error == other.error
        return False

    def __repr__(self) -> str:
        return f"TelegramRestoreResult(success={self.success}, found={self.found}, error={self.error!r})"


async def restore_from_telegram(bot, chat_id: str = None) -> TelegramRestoreResult:
    """
    Retrieves the latest pinned backup document from Telegram and restores the database.
    Checks owner DM (TELEGRAM_USER_ID) and group chat (TELEGRAM_GROUP_ID).
    Falls back to local JSON backup ONLY if its checksum is valid.
    """
    chats_to_check = []
    if chat_id:
        chats_to_check.append(str(chat_id))
    if TELEGRAM_USER_ID and str(TELEGRAM_USER_ID) not in chats_to_check:
        chats_to_check.append(str(TELEGRAM_USER_ID))
    if TELEGRAM_GROUP_ID and str(TELEGRAM_GROUP_ID) not in chats_to_check:
        chats_to_check.append(str(TELEGRAM_GROUP_ID))

    if not chats_to_check or not bot:
        logger.warning("No Telegram chat or bot available for cloud restore.")
        fallback_ok = restore_local_fallback_if_valid()
        return TelegramRestoreResult(
            success=fallback_ok,
            found=False,
            error=None if fallback_ok else "No Telegram chat or bot available for cloud restore."
        )

    candidates = []
    for target_chat in chats_to_check:
        try:
            chat = await bot.get_chat(chat_id=target_chat)
            pinned = getattr(chat, 'pinned_message', None)
            if not pinned or not pinned.document:
                logger.info(f"No pinned backup document found in Telegram chat {target_chat}.")
                continue

            is_backup = (
                (pinned.caption and "#PAYMENT_TRACKER_BACKUP" in pinned.caption) or
                ("backup" in (pinned.document.file_name or "").lower())
            )
            if not is_backup:
                logger.info(f"Pinned message in chat {target_chat} is not a payment tracker backup.")
                continue

            rev = 0
            if pinned.caption:
                m = re.search(r"Rev\s+(\d+)", pinned.caption)
                if m:
                    rev = int(m.group(1))

            candidates.append({
                'chat_id': target_chat,
                'file_id': pinned.document.file_id,
                'revision': rev,
                'file_name': pinned.document.file_name or "backup.json"
            })
        except Exception as e:
            logger.warning(f"Error checking chat {target_chat} for cloud backup: {e}")

    if not candidates:
        logger.info("No pinned backup document found in Telegram chats. Attempting local seed/fallback...")
        fallback_ok = restore_local_fallback_if_valid()
        return TelegramRestoreResult(
            success=fallback_ok,
            found=False,
            error=None if fallback_ok else "No pinned backup document found in Telegram chats."
        )

    # Sort candidates by revision descending so the highest monotonic revision is imported
    candidates.sort(key=lambda c: c['revision'], reverse=True)

    last_import_error = None
    for cand in candidates:
        target_chat = cand['chat_id']
        rev = cand['revision']
        logger.info(f"Attempting cloud backup from {target_chat} (Rev {rev}, {cand['file_name']}). Downloading...")
        try:
            file = await bot.get_file(cand['file_id'])
            download_path = DATA_DIR / "temp_cloud_backup.json"
            try:
                await file.download_to_drive(custom_path=download_path)
                data_dict = None
                if download_path.exists():
                    try:
                        with open(download_path, 'r', encoding='utf-8') as f:
                            data_dict = json.load(f)
                    except Exception as json_err:
                        logger.warning(f"Could not parse downloaded backup JSON: {json_err}")

                if data_dict and data_dict.get("format_version") == "workspace_v1":
                    payload_ws_id = str(data_dict.get("workspace_id") or "")
                    if not payload_ws_id:
                        res = {"success": False, "error": "Missing workspace_id in workspace backup payload"}
                    else:
                        # Verify workspace ID and source Telegram chat mapping agreement
                        ws_err = None
                        with LEDGER_LOCK:
                            with get_db_connection() as conn:
                                cur = conn.cursor()
                                cur.execute("SELECT id, chat_id, title FROM workspaces WHERE id = ?", (payload_ws_id,))
                                ws_by_id = cur.fetchone()
                                cur.execute("SELECT id, chat_id, title FROM workspaces WHERE chat_id = ?", (str(target_chat),))
                                ws_by_chat = cur.fetchone()

                                if ws_by_id and ws_by_id['chat_id'] and str(ws_by_id['chat_id']) != str(target_chat):
                                    ws_err = f"Workspace/chat mismatch: backup workspace '{payload_ws_id}' is mapped to chat '{ws_by_id['chat_id']}', not '{target_chat}'"
                                elif ws_by_chat and ws_by_chat['id'] != payload_ws_id:
                                    ws_err = f"Workspace mismatch: chat '{target_chat}' is already mapped to workspace '{ws_by_chat['id']}', cannot restore '{payload_ws_id}'"
                                else:
                                    # On empty install / missing workspace, create original workspace identity
                                    if not ws_by_id:
                                        now_utc = utc_now_iso()
                                        ws_title = data_dict.get("workspace_title") or data_dict.get("title") or "Workspace"
                                        c_id = int(target_chat) if str(target_chat).lstrip('-').isdigit() else None
                                        cur.execute("""
                                            INSERT OR IGNORE INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                                            VALUES (?, ?, 'supergroup', ?, 1, ?, ?)
                                        """, (payload_ws_id, c_id, ws_title, now_utc, now_utc))
                                        for mem in data_dict.get("members", []):
                                             m_uid = mem.get('telegram_user_id') or mem.get('user_id')
                                             if m_uid:
                                                 cur.execute("""
                                                     INSERT OR IGNORE INTO workspace_members (workspace_id, telegram_user_id, role, is_active, status, joined_at, updated_at)
                                                     VALUES (?, ?, ?, ?, ?, ?, ?)
                                                 """, (
                                                     payload_ws_id,
                                                     int(m_uid),
                                                     mem.get('role', 'member'),
                                                     mem.get('is_active', 1),
                                                     mem.get('status', 'active'),
                                                     mem.get('joined_at') or mem.get('created_at') or now_utc,
                                                     mem.get('updated_at', now_utc)
                                                 ))
                                        conn.commit()

                        if ws_err:
                            res = {"success": False, "error": ws_err}
                        else:
                            res = restore_workspace_from_json(payload_ws_id, data_dict)
                else:
                    # Global multi-tenant backup: never restore into a group
                    is_group_chat = str(target_chat).startswith('-') or (int(target_chat) < 0 if str(target_chat).lstrip('-').isdigit() else False)
                    if is_group_chat and data_dict:
                        res = {"success": False, "error": f"Refusing to restore full multi-tenant backup from group chat {target_chat}"}
                    else:
                        res = import_database_from_json(input_path=download_path, data_dict=data_dict)

                if res.get('success'):
                    logger.info(f"Cloud restore from {target_chat} (Rev {rev}) succeeded!")
                    return TelegramRestoreResult(success=True, found=True, error=None)
                else:
                    last_import_error = res.get('error') or "Failed to import downloaded backup JSON"
                    logger.warning(f"Cloud restore from {target_chat} (Rev {rev}) failed import: {last_import_error}")
            finally:
                if download_path.exists():
                    try:
                        download_path.unlink()
                    except OSError as cleanup_err:
                        logger.warning(f"Could not remove temp cloud backup file {download_path}: {cleanup_err}")
        except Exception as cand_err:
            last_import_error = str(cand_err)
            logger.warning(f"Error restoring candidate from {target_chat} (Rev {rev}): {cand_err}")

    if chat_id or last_import_error:
        fallback_ok = False
    else:
        logger.info("Cloud restore checks complete. Attempting local seed/fallback...")
        fallback_ok = restore_local_fallback_if_valid()

    return TelegramRestoreResult(
        success=fallback_ok,
        found=True,
        error=None if fallback_ok else (last_import_error or "Cloud backup found but import failed.")
    )


def export_workspace_to_json(workspace_id: str, output_path: Path = None, actor_user_id: int = 0) -> dict:
    """
    Exports a single workspace's complete dataset to a tenant-isolated versioned JSON structure.
    Computes a canonical SHA-256 checksum and logs an audit event.
    """
    if not workspace_id:
        return {"success": False, "error": "Missing workspace_id"}

    from utils.workspace_storage import get_workspace_backup_dir
    with EXPORT_LOCK:
        with LEDGER_LOCK:
            try:
                with get_db_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM workspaces WHERE id = ?", (str(workspace_id),))
                    ws_row = cursor.fetchone()
                    if not ws_row:
                        return {"success": False, "error": f"Workspace {workspace_id} not found"}

                    # Workspace settings
                    cursor.execute("SELECT key, value, updated_at FROM workspace_settings WHERE workspace_id = ?", (str(workspace_id),))
                    settings = [dict(r) for r in cursor.fetchall()]

                    # Workspace members
                    cursor.execute("SELECT telegram_user_id, username, display_name, role, is_active, status, joined_at FROM workspace_members WHERE workspace_id = ?", (str(workspace_id),))
                    members = [dict(r) for r in cursor.fetchall()]

                    # Workspace transactions
                    cursor.execute("SELECT * FROM transactions WHERE workspace_id = ? ORDER BY occurred_at ASC, id ASC", (str(workspace_id),))
                    transactions = []
                    while True:
                        row = cursor.fetchone()
                        if row is None:
                            break
                        transactions.append(dict(row))

                    # Custom menu items
                    cursor.execute("SELECT name, price, category, is_veg FROM custom_menu_items WHERE workspace_id = ?", (str(workspace_id),))
                    menu_items = [dict(r) for r in cursor.fetchall()]

                    # Payee categories
                    cursor.execute("SELECT payee_name, category FROM payee_categories WHERE workspace_id = ?", (str(workspace_id),))
                    payee_cats = [dict(r) for r in cursor.fetchall()]

                    # Recurring payments
                    cursor.execute("SELECT * FROM recurring_payments WHERE workspace_id = ?", (str(workspace_id),))
                    recurring = [dict(r) for r in cursor.fetchall()]

                    # Monthly reviews
                    cursor.execute("SELECT * FROM monthly_reviews WHERE workspace_id = ?", (str(workspace_id),))
                    reviews = [dict(r) for r in cursor.fetchall()]

                # Normalize dates/decimals for serialization
                for rows in (transactions, recurring, reviews):
                    for item in rows:
                        for k, v in item.items():
                            if isinstance(v, (datetime, )):
                                item[k] = v.isoformat()
                            elif v is not None and not isinstance(v, (int, float, str, bool)):
                                item[k] = str(v)

                now_utc = utc_now_iso()
                ws_dict = dict(ws_row)
                payload = {
                    "format_version": "workspace_v1",
                    "workspace_id": str(workspace_id),
                    "workspace_title": ws_dict.get("title", "Workspace"),
                    "exported_at": now_utc,
                    "settings": settings,
                    "members": members,
                    "transactions": transactions,
                    "custom_menu_items": menu_items,
                    "payee_categories": payee_cats,
                    "recurring_payments": recurring,
                    "monthly_reviews": reviews
                }

                canonical_str = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
                payload["checksum"] = hashlib.sha256(canonical_str.encode('utf-8')).hexdigest()

                target_path = output_path or (get_workspace_backup_dir(workspace_id) / f"backup_{workspace_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
                temp_path = target_path.with_suffix(".tmp")
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2, ensure_ascii=False)
                if target_path.exists():
                    target_path.unlink()
                temp_path.rename(target_path)

                from database.queries import get_workspace_member
                from config import SUPER_ADMIN_IDS
                amem = get_workspace_member(str(workspace_id), int(actor_user_id)) if actor_user_id else None
                a_role = amem.role if amem else ("owner" if int(actor_user_id or 0) in SUPER_ADMIN_IDS else "admin")
                from services.audit_service import log_audit_event
                log_audit_event(
                    workspace_id=str(workspace_id),
                    actor_user_id=actor_user_id,
                    actor_role=a_role,
                    action="backup_exported",
                    resource=f"workspace:{workspace_id}",
                    details={"path": str(target_path), "transactions_count": len(transactions)}
                )

                return {"success": True, "path": str(target_path), "payload": payload}
            except Exception as e:
                logger.error(f"Failed to export workspace {workspace_id}: {e}", exc_info=True)
                return {"success": False, "error": str(e)}


def restore_workspace_from_json(workspace_id: str, data_dict: dict, actor_user_id: int = 0) -> dict:
    """
    Restores a specific workspace from an isolated JSON backup payload.
    Validates format, workspace identity, and checksum.
    Executes atomically in a single SQLite transaction with automatic rollback.
    """
    if not workspace_id:
        return {"success": False, "error": "Missing workspace_id"}

    if not isinstance(data_dict, dict):
        return {"success": False, "error": "Invalid backup payload format"}

    if data_dict.get("format_version") != "workspace_v1":
        return {"success": False, "error": "Unsupported backup format version (expected 'workspace_v1')"}

    # Strict workspace isolation check
    payload_ws_id = str(data_dict.get("workspace_id") or "")
    if payload_ws_id != str(workspace_id):
        return {
            "success": False,
            "error": f"Workspace mismatch: Cannot restore backup from workspace '{payload_ws_id}' into workspace '{workspace_id}'"
        }

    # Verify checksum
    provided_checksum = data_dict.get("checksum")
    if not provided_checksum:
        return {"success": False, "error": "Missing checksum in workspace backup payload"}

    verify_payload = {k: v for k, v in data_dict.items() if k != "checksum"}
    expected_canonical = json.dumps(verify_payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    expected_checksum = hashlib.sha256(expected_canonical.encode('utf-8')).hexdigest()

    if provided_checksum != expected_checksum:
        return {"success": False, "error": "Checksum validation failed: corrupted or tampered backup payload"}

    with LEDGER_LOCK:
        # 1. Create pre-restore snapshot inside lock
        pre_snap = export_workspace_to_json(workspace_id, actor_user_id=actor_user_id)
        if not pre_snap.get("success"):
            logger.warning(f"Could not generate pre-restore snapshot for workspace {workspace_id}: {pre_snap.get('error')}")

        try:
            with get_db_connection() as conn:
                cursor = conn.cursor()
                now_utc = utc_now_iso()

                # Clean existing workspace domain rows
                cursor.execute("DELETE FROM transactions WHERE workspace_id = ?", (str(workspace_id),))
                cursor.execute("DELETE FROM custom_menu_items WHERE workspace_id = ?", (str(workspace_id),))
                cursor.execute("DELETE FROM payee_categories WHERE workspace_id = ?", (str(workspace_id),))
                cursor.execute("DELETE FROM recurring_payments WHERE workspace_id = ?", (str(workspace_id),))
                cursor.execute("DELETE FROM monthly_reviews WHERE workspace_id = ?", (str(workspace_id),))
                cursor.execute("DELETE FROM workspace_settings WHERE workspace_id = ?", (str(workspace_id),))

                # Restore settings
                for s in data_dict.get("settings", []):
                    cursor.execute("""
                        INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at)
                        VALUES (?, ?, ?, ?)
                    """, (str(workspace_id), s['key'], s['value'], s.get('updated_at') or now_utc))

                # Restore members
                for mem in data_dict.get("members", []):
                    m_uid = mem.get('telegram_user_id') or mem.get('user_id')
                    if m_uid:
                        cursor.execute("""
                            INSERT OR REPLACE INTO workspace_members (workspace_id, telegram_user_id, role, is_active, status, joined_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (
                            str(workspace_id),
                            int(m_uid),
                            mem.get('role', 'member'),
                            mem.get('is_active', 1),
                            mem.get('status', 'active'),
                            mem.get('joined_at') or mem.get('created_at') or now_utc,
                            mem.get('updated_at') or now_utc
                        ))

                # Restore transactions
                cursor.execute("PRAGMA table_info(transactions)")
                all_tx_cols = {row[1] for row in cursor.fetchall()}
                txs = data_dict.get("transactions", [])
                for tx in txs:
                    insert_data = {}
                    for col in all_tx_cols:
                        if col == 'id':
                            continue
                        if col == 'workspace_id':
                            insert_data[col] = str(workspace_id)
                        elif col == 'uid':
                            insert_data[col] = tx.get('uid') or tx.get('transaction_uid') or uuid.uuid4().hex
                        elif col in ('balance_before', 'balance_after'):
                            insert_data[col] = float(tx.get(col, 0.0) or 0.0)
                        elif col in tx:
                            insert_data[col] = tx[col]
                    if insert_data:
                        cols = list(insert_data.keys())
                        placeholders = ', '.join(['?'] * len(cols))
                        col_str = ', '.join(cols)
                        cursor.execute(f"INSERT INTO transactions ({col_str}) VALUES ({placeholders})", list(insert_data.values()))


                # Restore custom menu items
                for mi in data_dict.get("custom_menu_items", []):
                    cursor.execute("""
                        INSERT OR IGNORE INTO custom_menu_items (workspace_id, name, price, category, is_veg, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (str(workspace_id), mi['name'], mi['price'], mi.get('category', 'Snacks & Tea'), mi.get('is_veg', 1), mi.get('created_at') or now_utc))

                # Restore payee categories
                for pc in data_dict.get("payee_categories", []):
                    cursor.execute("""
                        INSERT OR REPLACE INTO payee_categories (workspace_id, payee_name, category, updated_at)
                        VALUES (?, ?, ?, ?)
                    """, (str(workspace_id), pc['payee_name'], pc['category'], pc.get('updated_at') or now_utc))

                # Restore recurring payments using actual schema columns
                for rp in data_dict.get("recurring_payments", []):
                    payee_name = rp.get('payee_name') or rp.get('title') or rp.get('payee') or 'Subscription'
                    cursor.execute("""
                        INSERT OR IGNORE INTO recurring_payments (
                            workspace_id, payee_name, amount, category, transaction_type,
                            frequency, interval_value, start_date, next_due_date, last_paid_date,
                            reminder_days_before, auto_log, status, notes, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        str(workspace_id),
                        payee_name,
                        rp.get('amount', 0.0),
                        rp.get('category') or 'Bills & Utilities',
                        rp.get('transaction_type', 'SENT'),
                        rp.get('frequency', 'MONTHLY'),
                        rp.get('interval_value', 1),
                        rp.get('start_date'),
                        rp.get('next_due_date'),
                        rp.get('last_paid_date'),
                        rp.get('reminder_days_before', rp.get('reminder_days', 1)),
                        rp.get('auto_log', 0),
                        rp.get('status', 'ACTIVE'),
                        rp.get('notes') or rp.get('end_date'),
                        rp.get('created_at') or now_utc,
                        rp.get('updated_at') or now_utc
                    ))

                # Restore monthly reviews
                for mr in data_dict.get("monthly_reviews", []):
                    cursor.execute("""
                        INSERT OR REPLACE INTO monthly_reviews (
                            workspace_id, year, month, total_income, total_expense, net_savings,
                            savings_rate_pct, top_category, top_category_amount, top_payee,
                            top_payee_amount, max_transaction_id, max_transaction_amount,
                            budget_allocated, budget_spent_pct, is_closed, reviewed_at,
                            notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        str(workspace_id), mr['year'], mr['month'], mr['total_income'],
                        mr['total_expense'], mr['net_savings'], mr['savings_rate_pct'],
                        mr.get('top_category'), mr.get('top_category_amount'),
                        mr.get('top_payee'), mr.get('top_payee_amount'),
                        mr.get('max_transaction_id'), mr.get('max_transaction_amount'),
                        mr.get('budget_allocated'), mr.get('budget_spent_pct'),
                        mr.get('is_closed', 1), mr.get('reviewed_at') or now_utc,
                        mr.get('notes'), mr.get('created_at') or now_utc
                    ))

                # Recalculate balance for this workspace
                from services.balance_service import recalculate_in_connection, validate_ledger_invariants
                recalculate_in_connection(conn, workspace_id=str(workspace_id))

                inv_errors = validate_ledger_invariants(workspace_id=str(workspace_id), conn=conn)
                if inv_errors:
                    conn.rollback()
                    raise ValueError(f"Ledger invariants violated after restore: {'; '.join(inv_errors)}")

                from database.queries import increment_revision_and_mark_dirty
                increment_revision_and_mark_dirty(conn)

                conn.commit()

            try:
                from services.task_manager import schedule_debounced_backup
                schedule_debounced_backup()
            except Exception:
                pass

            from database.queries import get_workspace_member
            from config import SUPER_ADMIN_IDS
            rmem = get_workspace_member(str(workspace_id), int(actor_user_id)) if actor_user_id else None
            r_role = rmem.role if rmem else ("owner" if int(actor_user_id or 0) in SUPER_ADMIN_IDS else "admin")
            from services.audit_service import log_audit_event
            log_audit_event(
                workspace_id=str(workspace_id),
                actor_user_id=actor_user_id,
                actor_role=r_role,
                action="backup_restored",
                resource=f"workspace:{workspace_id}",
                details={"restored_transactions": len(txs)}
            )

            return {
                "success": True,
                "restored_transactions": len(txs),
                "restored_menu_items": len(data_dict.get("custom_menu_items", [])),
                "restored_recurring": len(data_dict.get("recurring_payments", []))
            }
        except Exception as e:
            logger.error(f"Failed to restore workspace {workspace_id}: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

