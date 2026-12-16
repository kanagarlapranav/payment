from typing import Optional, List, Dict, Any, Tuple
from decimal import Decimal
import uuid
import sqlite3
from datetime import datetime
from database.models import Transaction
from database.db import get_db_connection, LEDGER_LOCK
from utils.dates import build_occurred_at, utc_now_iso
from utils.validation import (
    parse_decimal_amount,
    validate_transaction_type,
    validate_uid,
    validate_string_length,
    CENT,
)
from config import logger, RESTRICTED_USER_IDS, is_restricted_user

def increment_revision_and_mark_dirty(conn) -> int:
    """
    Increments the persisted backup_revision counter in settings by 1 and marks is_dirty = '1'.
    Must be called inside the active database transaction of a committed mutation under LEDGER_LOCK.
    Returns the new revision integer.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = 'backup_revision'")
    row = cursor.fetchone()
    current_rev = int(row['value']) if row and str(row['value']).isdigit() else 1
    new_rev = current_rev + 1
    now_utc = utc_now_iso()
    cursor.execute(
        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backup_revision', ?, ?)",
        (str(new_rev), now_utc)
    )
    cursor.execute(
        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('is_dirty', '1', ?)",
        (now_utc,)
    )
    return new_rev


# ==============================================================================
# WORKSPACE & MULTI-TENANT MANAGEMENT
# ==============================================================================

def get_default_workspace_id(conn=None) -> str:
    """
    Returns the system's default workspace ID from settings.
    Provisions one if missing (idempotent fallback).
    """
    if conn is not None:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
        row = cursor.fetchone()
        if row and row['value']:
            candidate_id = str(row['value'])
            cursor.execute("SELECT id FROM workspaces WHERE id = ? AND is_active = 1", (candidate_id,))
            if cursor.fetchone():
                return candidate_id

        cursor.execute("SELECT id FROM workspaces WHERE is_active = 1 ORDER BY created_at ASC LIMIT 1")
        ws_row = cursor.fetchone()
        if ws_row and ws_row['id']:
            ws_id = str(ws_row['id'])
            cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)", (ws_id, utc_now_iso()))
            return ws_id

        new_ws_id = str(uuid.uuid4())
        now_utc = utc_now_iso()
        cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)", (new_ws_id, now_utc))
        cursor.execute("""
            INSERT OR IGNORE INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
            VALUES (?, NULL, 'private', 'Default Workspace', 1, ?, ?)
        """, (new_ws_id, now_utc, now_utc))
        from config import TELEGRAM_USER_ID
        owner_uid = int(TELEGRAM_USER_ID) if TELEGRAM_USER_ID else 1
        cursor.execute("""
            INSERT OR IGNORE INTO workspace_members (workspace_id, telegram_user_id, role, is_active, status, joined_at, updated_at)
            VALUES (?, ?, 'owner', 1, 'active', ?, ?)
        """, (new_ws_id, owner_uid, now_utc, now_utc))
        return new_ws_id

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
        row = cursor.fetchone()
        if row and row['value']:
            candidate_id = str(row['value'])
            cursor.execute("SELECT id FROM workspaces WHERE id = ? AND is_active = 1", (candidate_id,))
            if cursor.fetchone():
                return candidate_id

    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
            row = cursor.fetchone()
            if row and row['value']:
                candidate_id = str(row['value'])
                cursor.execute("SELECT id FROM workspaces WHERE id = ? AND is_active = 1", (candidate_id,))
                if cursor.fetchone():
                    return candidate_id

            # Fallback: check workspaces table for oldest active workspace
            cursor.execute("SELECT id FROM workspaces WHERE is_active = 1 ORDER BY created_at ASC LIMIT 1")
            ws_row = cursor.fetchone()
            if ws_row and ws_row['id']:
                ws_id = str(ws_row['id'])
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)", (ws_id, utc_now_iso()))
                conn.commit()
                return ws_id

            # Provision new default workspace
            new_ws_id = str(uuid.uuid4())
            now_utc = utc_now_iso()
            cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)", (new_ws_id, now_utc))
            cursor.execute("""
                INSERT OR IGNORE INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                VALUES (?, 0, 'private', 'Primary Workspace', 1, ?, ?)
            """, (new_ws_id, now_utc, now_utc))
            from config import TELEGRAM_USER_ID
            owner_uid = int(TELEGRAM_USER_ID) if TELEGRAM_USER_ID else 1
            cursor.execute("""
                INSERT OR IGNORE INTO workspace_members (workspace_id, telegram_user_id, role, is_active, status, joined_at, updated_at)
                VALUES (?, ?, 'owner', 1, 'active', ?, ?)
            """, (new_ws_id, owner_uid, now_utc, now_utc))
            conn.commit()
            return new_ws_id

class RowDict(dict):
    """Dict subclass allowing dot-notation attribute access alongside standard dict indexing."""
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(f"'RowDict' object has no attribute '{name}'")

    def __setattr__(self, name, value):
        self[name] = value

    def __delattr__(self, name):
        try:
            del self[name]
        except KeyError:
            raise AttributeError(f"'RowDict' object has no attribute '{name}'")

def get_or_create_workspace(
    chat_id: int | str,
    chat_type: str = "private",
    title: str = "",
    creator_user_id: Optional[int] = None,
    username: str = "",
    display_name: str = ""
) -> RowDict:
    """
    Retrieves an existing workspace by chat_id or creates a new one.
    Thread-safe under LEDGER_LOCK.
    """
    norm_chat_type = str(chat_type or "private").lower()
    if norm_chat_type == "private":
        norm_chat_type = "dm"

    with LEDGER_LOCK:
        now_utc = utc_now_iso()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM workspaces WHERE chat_id = ? AND is_active = 1", (int(chat_id),))
            row = cursor.fetchone()
            if row:
                return RowDict(dict(row))
            
            ws_id = str(uuid.uuid4())
            clean_title = (title or "").strip()[:200]
            cursor.execute("""
                INSERT INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
            """, (ws_id, int(chat_id), norm_chat_type, clean_title, now_utc, now_utc))
            conn.commit()

            if creator_user_id is not None:
                add_workspace_member(
                    workspace_id=ws_id,
                    telegram_user_id=int(creator_user_id),
                    username=username,
                    display_name=display_name,
                    role="owner"
                )

            return RowDict({
                'id': ws_id,
                'chat_id': int(chat_id),
                'chat_type': norm_chat_type,
                'title': clean_title,
                'is_active': 1,
                'created_at': now_utc,
                'updated_at': now_utc
            })

def get_workspace_by_id(workspace_id: str) -> RowDict | None:
    """Fetches a workspace by its unique ID."""
    if not workspace_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workspaces WHERE id = ? AND is_active = 1", (str(workspace_id),))
        row = cursor.fetchone()
        return RowDict(dict(row)) if row else None

def get_workspace_by_chat_id(chat_id: int | str) -> RowDict | None:
    """Fetches a workspace by Telegram chat ID."""
    if chat_id is None:
        return None
    try:
        c_int = int(chat_id)
    except (ValueError, TypeError):
        c_int = None
    c_str = str(chat_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if c_int is not None:
            cursor.execute("SELECT * FROM workspaces WHERE (chat_id = ? OR chat_id = ?) AND is_active = 1", (c_int, c_str))
        else:
            cursor.execute("SELECT * FROM workspaces WHERE chat_id = ? AND is_active = 1", (c_str,))
        row = cursor.fetchone()
        return RowDict(dict(row)) if row else None

def get_all_active_workspaces() -> list[RowDict]:
    """Fetches all active workspaces."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workspaces WHERE is_active = 1 ORDER BY created_at ASC")
        return [RowDict(dict(r)) for r in cursor.fetchall()]

def update_workspace_title(workspace_id: str, title: str) -> None:
    """Updates the title of a workspace."""
    if not workspace_id or not title:
        return
    with LEDGER_LOCK:
        now_utc = utc_now_iso()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE workspaces SET title = ?, updated_at = ? WHERE id = ?",
                (title.strip()[:200], now_utc, str(workspace_id))
            )
            conn.commit()

def create_custom_workspace(
    title: str,
    creator_user_id: int | str,
    username: str = "",
    display_name: str = ""
) -> RowDict:
    """Creates a custom standalone workspace not bound to a telegram chat."""
    import time, random
    synthetic_chat_id = -abs(int(time.time() * 1000) % 1000000000 + random.randint(1000000000, 2000000000))
    ws = get_or_create_workspace(
        chat_id=synthetic_chat_id,
        chat_type="group",
        title=title,
        creator_user_id=creator_user_id,
        username=username,
        display_name=display_name
    )
    try:
        from bot.feature_registry import seed_default_feature_permissions
        seed_default_feature_permissions(ws.id)
    except Exception:
        pass
    return ws

def ensure_all_user_workspaces(current_chat_title: Optional[str] = None, current_chat_id: Optional[int] = None) -> None:
    """
    Ensures that:
    1. The owner and all known users/members have their personal DM workspaces provisioned.
    2. Group chat workspace title reflects the real group title (e.g. Payment (Group) instead of Primary Workspace).
    3. Global bot owner is an admin/owner of all workspaces so they can inspect and manage them.
    """
    import config
    owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
    try:
        owner_id = int(owner_id) if owner_id is not None else None
    except (ValueError, TypeError):
        owner_id = None

    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            # 1. Update group chat titles and ensure members for all group workspaces
            now_utc = utc_now_iso()
            cursor.execute("SELECT id, chat_id, title FROM workspaces WHERE (chat_type IN ('group', 'supergroup') OR chat_id < 0) AND is_active = 1")
            group_workspaces_list = cursor.fetchall()
            if not group_workspaces_list and current_chat_id is not None and int(current_chat_id) < 0:
                cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
                d_row = cursor.fetchone()
                if d_row and d_row['value']:
                    new_grp_id = str(d_row['value'])
                else:
                    cursor.execute("""
                        SELECT workspace_id, COUNT(*) as cnt 
                        FROM transactions 
                        WHERE workspace_id IS NOT NULL AND workspace_id != '' 
                        GROUP BY workspace_id 
                        ORDER BY cnt DESC LIMIT 1
                    """)
                    top_tx = cursor.fetchone()
                    if top_tx and top_tx['workspace_id']:
                        new_grp_id = str(top_tx['workspace_id'])
                    else:
                        import config
                        new_grp_id = getattr(config, 'DEFAULT_FALLBACK_WORKSPACE_ID', '').strip() or str(uuid.uuid4())

                c_title = (current_chat_title or "Payment").strip()
                if not c_title.endswith("(Group)"):
                    c_title = f"{c_title} (Group)"
                cursor.execute("""
                    INSERT INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                    VALUES (?, ?, 'supergroup', ?, 1, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        title = excluded.title,
                        is_active = 1,
                        updated_at = excluded.updated_at
                """, (new_grp_id, int(current_chat_id), c_title, now_utc, now_utc))
                group_workspaces_list = [{'id': new_grp_id, 'chat_id': int(current_chat_id), 'title': c_title}]

            # Determine canonical default group workspace
            canonical_default_ws_id = None
            if current_chat_id is not None and int(current_chat_id) < 0:
                for g_row in group_workspaces_list:
                    if g_row['chat_id'] == int(current_chat_id):
                        canonical_default_ws_id = g_row['id']
                        break

            if not canonical_default_ws_id:
                import config
                tg_grp = getattr(config, 'TELEGRAM_GROUP_ID', None)
                if tg_grp:
                    for g_row in group_workspaces_list:
                        if g_row['chat_id'] == int(tg_grp):
                            canonical_default_ws_id = g_row['id']
                            break

            if not canonical_default_ws_id:
                for g_row in group_workspaces_list:
                    if g_row['title'] and 'Payment' in g_row['title']:
                        canonical_default_ws_id = g_row['id']
                        break

            if not canonical_default_ws_id and group_workspaces_list:
                canonical_default_ws_id = group_workspaces_list[0]['id']

            if not canonical_default_ws_id:
                from config import DEFAULT_FALLBACK_WORKSPACE_ID
                canonical_default_ws_id = DEFAULT_FALLBACK_WORKSPACE_ID or str(uuid.uuid4())

            # Only write settings.default_workspace_id when it is missing, empty, or points to an invalid/nonexistent row
            cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
            curr_d_row = cursor.fetchone()
            existing_default_id = curr_d_row['value'] if curr_d_row and curr_d_row['value'] else None

            existing_is_valid = False
            if existing_default_id:
                cursor.execute("SELECT id FROM workspaces WHERE id = ? AND is_active = 1", (existing_default_id,))
                existing_is_valid = bool(cursor.fetchone())

            if existing_is_valid:
                logger.warning(
                    f"ensure_all_user_workspaces: keeping existing valid default_workspace_id={existing_default_id} "
                    f"(not overwriting with canonical={canonical_default_ws_id})"
                )
                effective_default_ws_id = existing_default_id
            else:
                logger.warning(
                    f"ensure_all_user_workspaces: replacing invalid/missing default_workspace_id ({existing_default_id}) "
                    f"with {canonical_default_ws_id}"
                )
                cursor.execute(
                    "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('default_workspace_id', ?, ?)",
                    (canonical_default_ws_id, now_utc),
                )
                effective_default_ws_id = canonical_default_ws_id

            # Check for orphaned rows without altering them (fail loud, never re-home silently)
            cursor.execute("""
                SELECT COUNT(*) FROM transactions 
                WHERE workspace_id IS NULL 
                   OR workspace_id = '' 
                   OR workspace_id NOT IN (SELECT id FROM workspaces)
            """)
            orphaned_tx_count = cursor.fetchone()[0]
            if orphaned_tx_count > 0:
                logger.warning(
                    f"orphaned rows detected, left in place for manual repair: {orphaned_tx_count} orphaned rows in transactions"
                )

            for g_row in group_workspaces_list:
                grp_id = g_row['id']
                grp_chat_id = g_row['chat_id']

                if current_chat_id is not None and current_chat_title and grp_chat_id == int(current_chat_id):
                    clean_title = current_chat_title.strip()
                    if not clean_title.endswith("(Group)"):
                        clean_title = f"{clean_title} (Group)"
                    if not g_row['title'] or g_row['title'] in ('Primary Workspace', 'Workspace', '') or g_row['title'].startswith('Chat_'):
                        cursor.execute(
                            "UPDATE workspaces SET title = ?, updated_at = ? WHERE id = ?",
                            (clean_title, now_utc, grp_id)
                        )
                elif not g_row['title'] or g_row['title'] in ('Primary Workspace', 'Workspace', ''):
                    cursor.execute(
                        "UPDATE workspaces SET title = 'Payment (Group)', updated_at = ? WHERE id = ?",
                        (now_utc, grp_id)
                    )

                if owner_id:
                    cursor.execute("SELECT id FROM workspace_members WHERE workspace_id = ? AND telegram_user_id = ?", (grp_id, owner_id))
                    if not cursor.fetchone():
                        cursor.execute("""
                            INSERT OR REPLACE INTO workspace_members 
                            (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                            VALUES (?, ?, 'owner', 'Owner', 'owner', 1, ?, ?)
                        """, (grp_id, owner_id, now_utc, now_utc))
                    else:
                        cursor.execute("UPDATE workspace_members SET role = 'owner', is_active = 1 WHERE workspace_id = ? AND telegram_user_id = ?", (grp_id, owner_id))

            # 2. Collect all known user IDs with their best display names / usernames
            known_users: dict[int, tuple[str, str]] = {}
            if owner_id:
                known_users[owner_id] = ("Pranav", "pranav")

            # From workspace_members
            cursor.execute("SELECT telegram_user_id, display_name, username FROM workspace_members")
            for r in cursor.fetchall():
                try:
                    uid = int(r['telegram_user_id'])
                    dname = r['display_name'] or ""
                    uname = r['username'] or ""
                    if uid not in known_users or (not known_users[uid][0] and dname):
                        known_users[uid] = (dname or f"User {uid}", uname)
                except Exception:
                    pass

            # From access_requests (only approved requests)
            cursor.execute("SELECT telegram_user_id, display_name, username FROM access_requests WHERE status = 'approved'")
            for r in cursor.fetchall():
                try:
                    uid = int(r['telegram_user_id'])
                    dname = r['display_name'] or ""
                    uname = r['username'] or ""
                    if uid not in known_users or (not known_users[uid][0] and dname):
                        known_users[uid] = (dname or f"User {uid}", uname)
                except Exception:
                    pass

            # From transactions
            cursor.execute("SELECT DISTINCT telegram_user_id, person_name FROM transactions WHERE telegram_user_id IS NOT NULL")
            for r in cursor.fetchall():
                try:
                    uid = int(r['telegram_user_id'])
                    pname = r['person_name'] or ""
                    if uid not in known_users:
                        known_users[uid] = (pname or f"User {uid}", "")
                except Exception:
                    pass

            # 3. For every known user, ensure a DM personal workspace exists (chat_id = uid, chat_type = 'dm')
            # NOTE: Owner uses Payment (Group) directly - do not auto-provision personal workspace for owner.
            for uid, (dname, uname) in known_users.items():
                if uid <= 0 or (owner_id and uid == owner_id):
                    continue  # groups have negative chat_ids; owner uses group directly

                cursor.execute("SELECT id, title FROM workspaces WHERE chat_id = ? AND is_active = 1", (uid,))
                ws_row = cursor.fetchone()
                clean_name = (dname if dname and not dname.startswith("User ") else (uname or f"User {uid}"))
                ws_title = f"{clean_name} (Personal)"
                user_role = 'member'

                if not ws_row:
                    ws_id = str(uuid.uuid4())
                    cursor.execute("""
                        INSERT INTO workspaces (id, chat_id, chat_type, title, is_active, created_at, updated_at)
                        VALUES (?, ?, 'dm', ?, 1, ?, ?)
                    """, (ws_id, uid, ws_title, now_utc, now_utc))
                    cursor.execute("""
                        INSERT OR REPLACE INTO workspace_members 
                        (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """, (ws_id, uid, uname, clean_name, user_role, now_utc, now_utc))
                    if owner_id and owner_id != uid:
                        cursor.execute("""
                            INSERT OR REPLACE INTO workspace_members 
                            (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                            VALUES (?, ?, 'owner', 'Owner', 'owner', 1, ?, ?)
                        """, (ws_id, owner_id, now_utc, now_utc))
                else:
                    curr_title = ws_row['title'] or ""
                    if curr_title in ("Workspace", "Primary Workspace", "") or curr_title == str(uid) or curr_title.startswith("Chat_") or (is_restricted_user(uid, workspace_id=ws_row['id']) and curr_title != ws_title):
                        cursor.execute(
                            "UPDATE workspaces SET title = ?, updated_at = ? WHERE id = ?",
                            (ws_title, now_utc, ws_row['id'])
                        )
                        conn.commit()
                    if owner_id and owner_id != uid:
                        cursor.execute("SELECT id FROM workspace_members WHERE workspace_id = ? AND telegram_user_id = ?", (ws_row['id'], owner_id))
                        if not cursor.fetchone():
                            cursor.execute("""
                                INSERT OR REPLACE INTO workspace_members 
                                (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                                VALUES (?, ?, 'owner', 'Owner', 'owner', 1, ?, ?)
                            """, (ws_row['id'], owner_id, now_utc, now_utc))

            # 5. Enforce restricted users are never owner in workspaces where they are restricted
            from config import get_restricted_user_ids
            cursor.execute("SELECT id FROM workspaces WHERE is_active = 1")
            active_ws_rows = cursor.fetchall()
            for ws_r in active_ws_rows:
                ws_id_val = ws_r['id']
                restricted_uids = get_restricted_user_ids(workspace_id=ws_id_val)
                for r_uid in restricted_uids:
                    cursor.execute(
                        "UPDATE workspace_members SET role = 'member' WHERE workspace_id = ? AND telegram_user_id = ? AND role = 'owner'",
                        (ws_id_val, r_uid)
                    )

            # 6. Recalculate balance for default workspace
            cursor.execute("SELECT value FROM settings WHERE key = 'default_workspace_id'")
            d_row = cursor.fetchone()
            default_ws_id = str(d_row['value']) if d_row and d_row['value'] else get_default_workspace_id()

            from services.balance_service import recalculate_in_connection
            try:
                recalculate_in_connection(conn, workspace_id=default_ws_id)
            except Exception as b_err:
                logger.warning(f"ensure_all_user_workspaces balance recalculation notice: {b_err}")

            conn.commit()

def get_user_workspaces(telegram_user_id: int | str) -> list[RowDict]:
    """Fetches all workspaces where the given user is an active member."""
    if not telegram_user_id:
        return []
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT w.*, wm.role as user_role 
            FROM workspaces w
            JOIN workspace_members wm ON w.id = wm.workspace_id
            WHERE wm.telegram_user_id = ? AND wm.is_active = 1 AND w.is_active = 1
            ORDER BY w.created_at ASC
        """, (int(telegram_user_id),))
        return [RowDict(dict(r)) for r in cursor.fetchall()]

def get_workspace_member_record(workspace_id: str, telegram_user_id: int | str) -> RowDict | None:
    """Fetches membership record for a specific user in a workspace regardless of is_active status."""
    if not workspace_id or not telegram_user_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM workspace_members 
            WHERE workspace_id = ? AND telegram_user_id = ?
        """, (str(workspace_id), int(telegram_user_id)))
        row = cursor.fetchone()
        return RowDict(dict(row)) if row else None

def get_workspace_member(workspace_id: str, telegram_user_id: int | str) -> RowDict | None:
    """Fetches membership record for a specific user in a workspace."""
    if not workspace_id or not telegram_user_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM workspace_members 
            WHERE workspace_id = ? AND telegram_user_id = ? AND is_active = 1
        """, (str(workspace_id), int(telegram_user_id)))
        row = cursor.fetchone()
        return RowDict(dict(row)) if row else None

def get_all_workspace_members(workspace_id: str) -> list[RowDict]:
    """Fetches all active members in a workspace."""
    if not workspace_id:
        return []
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM workspace_members 
            WHERE workspace_id = ? AND is_active = 1 
            ORDER BY joined_at ASC
        """, (str(workspace_id),))
        return [RowDict(dict(r)) for r in cursor.fetchall()]

def add_workspace_member(
    workspace_id: str,
    telegram_user_id: int | str,
    username: str = "",
    display_name: str = "",
    role: str = "member",
    is_explicit_readd: bool = False,
    is_auto_add: bool = False
) -> RowDict | None:
    """
    Adds or updates a user's membership in a workspace.
    Valid roles: 'owner', 'admin', 'member', 'viewer'.
    If is_auto_add is True and the user was previously removed, auto-add is rejected.
    Otherwise, an explicit add clears any existing removed marker and adds the member.
    """
    if not workspace_id or not telegram_user_id:
        return None
    uid = int(telegram_user_id)
    ws_id_str = str(workspace_id)
    valid_roles = {'owner', 'admin', 'member', 'viewer'}
    clean_role = role.lower() if role and role.lower() in valid_roles else 'member'
    if is_restricted_user(uid, workspace_id=ws_id_str) and clean_role == 'owner':
        clean_role = 'member'
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            if is_auto_add and not is_explicit_readd:
                cursor.execute("""
                    SELECT value FROM workspace_settings
                    WHERE workspace_id = ? AND key = ?
                """, (ws_id_str, f"removed_user:{uid}"))
                if cursor.fetchone():
                    logger.info(f"add_workspace_member auto-add rejected: user {uid} was removed from workspace {ws_id_str}")
                    return None
            else:
                cursor.execute("""
                    DELETE FROM workspace_settings
                    WHERE workspace_id = ? AND key = ?
                """, (ws_id_str, f"removed_user:{uid}"))

            cursor.execute("""
                SELECT id FROM workspace_members
                WHERE workspace_id = ? AND telegram_user_id = ?
            """, (ws_id_str, uid))
            existing_member = cursor.fetchone()
            if existing_member:
                cursor.execute("""
                    UPDATE workspace_members
                    SET username = ?, display_name = ?, role = ?, is_active = 1, updated_at = ?
                    WHERE id = ?
                """, (str(username or ""), str(display_name or ""), clean_role, now_utc, existing_member[0]))
            else:
                cursor.execute("""
                    INSERT INTO workspace_members (
                        workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """, (ws_id_str, uid, str(username or ""), str(display_name or ""), clean_role, now_utc, now_utc))
            conn.commit()
            return RowDict({
                'workspace_id': ws_id_str,
                'telegram_user_id': uid,
                'username': str(username or ""),
                'display_name': str(display_name or ""),
                'role': clean_role,
                'is_active': 1,
                'updated_at': now_utc
            })

def update_workspace_member_role(workspace_id: str, telegram_user_id: int, new_role: str) -> bool:
    """Updates role for a workspace member."""
    valid_roles = {'owner', 'admin', 'member', 'viewer'}
    if not new_role or new_role.lower() not in valid_roles:
        raise ValueError(f"Invalid role: {new_role}. Allowed: {sorted(valid_roles)}")
    if is_restricted_user(telegram_user_id, workspace_id=workspace_id) and new_role.lower() == 'owner':
        raise ValueError("Restricted users cannot be assigned the owner role.")
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE workspace_members 
                SET role = ?, updated_at = ? 
                WHERE workspace_id = ? AND telegram_user_id = ? AND is_active = 1
            """, (new_role.lower(), now_utc, str(workspace_id), int(telegram_user_id)))
            conn.commit()
            return cursor.rowcount > 0

def remove_workspace_member(workspace_id: str, telegram_user_id: int | str) -> bool:
    """Removes a user from a workspace and clears any active workspace override."""
    if not workspace_id or not telegram_user_id:
        return False
    uid = int(telegram_user_id)
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM workspace_settings WHERE key = ?", (f"user_active_ws:{uid}",))
            cursor.execute("DELETE FROM settings WHERE key = ?", (f"user_active_ws:{uid}",))
            cursor.execute("""
                INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at)
                VALUES (?, ?, '1', ?)
            """, (str(workspace_id), f"removed_user:{uid}", now_utc))
            cursor.execute(
                "DELETE FROM workspace_members WHERE workspace_id = ? AND telegram_user_id = ?",
                (str(workspace_id), uid)
            )
            conn.commit()
            removed = cursor.rowcount > 0
    try:
        from bot.auth import set_user_active_workspace
        set_user_active_workspace(uid, None)
    except Exception:
        pass
    try:
        from services.dashboard_auth import revoke_user_sessions
        revoke_user_sessions(workspace_id, uid)
    except Exception:
        pass
    return removed

def get_access_request(telegram_user_id: int) -> RowDict | None:
    """Fetches access request for a user."""
    if not telegram_user_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM access_requests WHERE telegram_user_id = ?", (int(telegram_user_id),))
        row = cursor.fetchone()
        return RowDict(dict(row)) if row else None

def create_access_request(telegram_user_id: int, username: str, display_name: str, chat_id: int, chat_type: str = "private", workspace_id: str = None) -> RowDict:
    """Creates or updates a pending access request."""
    now_utc = utc_now_iso()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT telegram_user_id FROM access_requests WHERE telegram_user_id = ?", (int(telegram_user_id),))
        if cursor.fetchone():
            cursor.execute("""
                UPDATE access_requests
                SET workspace_id = COALESCE(?, access_requests.workspace_id),
                    username = ?,
                    display_name = ?,
                    chat_id = ?,
                    chat_type = ?,
                    status = 'pending',
                    requested_at = ?
                WHERE telegram_user_id = ?
            """, (str(workspace_id) if workspace_id else None, str(username or ""), str(display_name or ""), int(chat_id), str(chat_type or "private"), now_utc, int(telegram_user_id)))
        else:
            cursor.execute("""
                INSERT INTO access_requests (telegram_user_id, workspace_id, username, display_name, chat_id, chat_type, status, requested_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """, (int(telegram_user_id), str(workspace_id) if workspace_id else None, str(username or ""), str(display_name or ""), int(chat_id), str(chat_type or "private"), now_utc))
        conn.commit()
        return RowDict({
            'telegram_user_id': int(telegram_user_id),
            'workspace_id': str(workspace_id) if workspace_id else None,
            'username': str(username or ""),
            'display_name': str(display_name or ""),
            'chat_id': int(chat_id),
            'chat_type': str(chat_type or "private"),
            'status': 'pending',
            'requested_at': now_utc
        })


def update_access_request_status(telegram_user_id: int, status: str, reviewed_by: int = None) -> bool:
    """Updates access request status ('approved', 'rejected', 'pending')."""
    now_utc = utc_now_iso()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE access_requests
            SET status = ?, reviewed_at = ?, reviewed_by = ?
            WHERE telegram_user_id = ?
        """, (str(status).lower(), now_utc, int(reviewed_by) if reviewed_by else None, int(telegram_user_id)))
        conn.commit()
        return cursor.rowcount > 0

def get_all_users_for_permissions() -> list[RowDict]:
    """Fetches all known users from workspace_members and access_requests for permission administration."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT 
                u.telegram_user_id,
                u.workspace_id,
                u.workspace_title,
                u.username,
                u.display_name,
                u.is_active,
                u.joined_at,
                u.request_status,
                u.role
            FROM (
                SELECT 
                    wm.telegram_user_id,
                    wm.workspace_id,
                    COALESCE(NULLIF(w.title, ''), 'Workspace') as workspace_title,
                    COALESCE(wm.username, '') as username,
                    COALESCE(wm.display_name, '') as display_name,
                    COALESCE(wm.is_active, 0) as is_active,
                    wm.joined_at,
                    COALESCE(ar.status, 'approved') as request_status,
                    wm.role
                FROM workspace_members wm
                LEFT JOIN workspaces w ON wm.workspace_id = w.id
                LEFT JOIN access_requests ar ON wm.telegram_user_id = ar.telegram_user_id
                WHERE (w.is_active = 1 OR w.id IS NULL)
                UNION ALL
                SELECT 
                    ar.telegram_user_id,
                    ar.workspace_id,
                    COALESCE(NULLIF(w.title, ''), 'Workspace') as workspace_title,
                    COALESCE(ar.username, '') as username,
                    COALESCE(ar.display_name, '') as display_name,
                    CASE WHEN ar.status = 'approved' THEN 1 ELSE 0 END as is_active,
                    ar.requested_at as joined_at,
                    ar.status as request_status,
                    'viewer' as role
                FROM access_requests ar
                LEFT JOIN workspaces w ON ar.workspace_id = w.id
                WHERE ar.telegram_user_id NOT IN (SELECT telegram_user_id FROM workspace_members)
            ) u
            ORDER BY is_active DESC, 
                CASE role
                    WHEN 'owner' THEN 4
                    WHEN 'admin' THEN 3
                    WHEN 'member' THEN 2
                    WHEN 'viewer' THEN 1
                    ELSE 0
                END DESC, 
                telegram_user_id ASC,
                workspace_title ASC
        """)
        return [RowDict(dict(r)) for r in cursor.fetchall()]

def set_user_permission_and_role(telegram_user_id: int, role: str, is_active: bool = True, workspace_id: str = None) -> bool:
    """Updates role and active status for a user, optionally scoped to a specific workspace."""
    valid_roles = {'owner', 'admin', 'member', 'viewer'}
    clean_role = role.lower() if role and role.lower() in valid_roles else 'member'
    if is_restricted_user(telegram_user_id, workspace_id=workspace_id) and clean_role == 'owner':
        clean_role = 'member'
    active_val = 1 if is_active else 0
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT username, display_name FROM access_requests WHERE telegram_user_id = ?", (int(telegram_user_id),))
            ar_row = cursor.fetchone()
            uname = ar_row['username'] if ar_row and ar_row['username'] else ""
            dname = ar_row['display_name'] if ar_row and ar_row['display_name'] else ""

            # Check existing workspace members for better username/display_name
            cursor.execute("SELECT username, display_name FROM workspace_members WHERE telegram_user_id = ? AND (username != '' OR display_name != '') LIMIT 1", (int(telegram_user_id),))
            ex_row = cursor.fetchone()
            if ex_row:
                if ex_row['username']: uname = ex_row['username']
                if ex_row['display_name']: dname = ex_row['display_name']

            target_ws_id = str(workspace_id or "")
            if target_ws_id:
                cursor.execute("""
                    SELECT id FROM workspace_members 
                    WHERE workspace_id = ? AND telegram_user_id = ?
                """, (target_ws_id, int(telegram_user_id)))
                if not cursor.fetchone():
                    # Refuse resurrection if user was removed from this workspace
                    cursor.execute("""
                        SELECT value FROM workspace_settings
                        WHERE workspace_id = ? AND key = ?
                    """, (target_ws_id, f"removed_user:{int(telegram_user_id)}"))
                    if cursor.fetchone():
                        logger.info(f"set_user_permission_and_role: refused resurrection of removed user {telegram_user_id} in {target_ws_id}")
                        return False
                    # Target user is not yet in this workspace; add them directly to this workspace
                    cursor.execute("""
                        INSERT INTO workspace_members (workspace_id, telegram_user_id, role, username, display_name, is_active, status, joined_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """, (target_ws_id, int(telegram_user_id), clean_role, uname, dname, active_val, now_utc, now_utc))
                    conn.commit()
                    return True
            else:
                cursor.execute("""
                    SELECT workspace_id FROM workspace_members 
                    WHERE telegram_user_id = ? 
                    ORDER BY joined_at DESC LIMIT 1
                """, (int(telegram_user_id),))
                found_row = cursor.fetchone()
                target_ws_id = str(found_row['workspace_id']) if found_row else str(get_default_workspace_id() or "")

            if target_ws_id:
                cursor.execute("""
                    SELECT id FROM workspace_members 
                    WHERE workspace_id = ? AND telegram_user_id = ?
                """, (target_ws_id, int(telegram_user_id)))
                if not cursor.fetchone():
                    cursor.execute("""
                        SELECT value FROM workspace_settings
                        WHERE workspace_id = ? AND key = ?
                    """, (target_ws_id, f"removed_user:{int(telegram_user_id)}"))
                    if cursor.fetchone():
                        logger.info(f"set_user_permission_and_role: refused resurrection of removed user {telegram_user_id} in {target_ws_id}")
                        return False
                    cursor.execute("""
                        INSERT OR REPLACE INTO workspace_members 
                        (workspace_id, telegram_user_id, username, display_name, role, is_active, joined_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (target_ws_id, int(telegram_user_id), uname, dname, clean_role, active_val, now_utc, now_utc))
                else:
                    cursor.execute("""
                        UPDATE workspace_members 
                        SET role = ?, is_active = ?, updated_at = ?
                        WHERE workspace_id = ? AND telegram_user_id = ?
                    """, (clean_role, active_val, now_utc, target_ws_id, int(telegram_user_id)))

            req_status = 'approved' if is_active else 'rejected'
            cursor.execute("""
                UPDATE access_requests
                SET status = ?, reviewed_at = ?
                WHERE telegram_user_id = ?
            """, (req_status, now_utc, int(telegram_user_id)))
            conn.commit()

        # Update local backup after role change
        try:
            from services.backup_service import export_database_to_json
            export_database_to_json()
        except Exception as bkp_err:
            logger.debug(f"Notice exporting backup after role change: {bkp_err}")

        return True

def _require_ws(workspace_id: str) -> str:
    """Validates that a workspace_id is provided, failing closed."""
    from database.models import _UNSET
    if workspace_id is _UNSET or not workspace_id:
        import os
        if os.environ.get("PAYMENT_TRACKER_ENV") == "test":
            return get_default_workspace_id()
        raise ValueError("workspace_id is required for this operation")
    return str(workspace_id).strip()

def get_workspace_setting(workspace_id: str, key: str, default: str = None) -> str | None:
    """
    Dual-read helper: checks workspace_settings first, then global settings table only for default workspace.
    Non-default workspaces use workspace_settings exclusively to prevent settings bleed.
    Fails closed when workspace_id is omitted (except in test environment).
    """
    if not key:
        return default
    ws_id = _require_ws(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM workspace_settings WHERE workspace_id = ? AND key = ?", (ws_id, key))
        row = cursor.fetchone()
        if row and row['value'] is not None:
            return str(row['value'])
        is_isolated = key.endswith('_cap') or key in ('per_tx_cap', 'monthly_spending_cap', 'restricted_user_ids')
        if not is_isolated or ws_id == get_default_workspace_id():
            cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
            global_row = cursor.fetchone()
            if global_row and global_row['value'] is not None:
                return str(global_row['value'])
        return default

def set_workspace_setting(workspace_id: str, key: str, value: str) -> str:
    """
    Sets a setting in workspace_settings.
    Mirrors to global settings table ONLY when target workspace is the default workspace (and not cap settings).
    Fails closed when workspace_id is omitted (except in test environment).
    """
    ws_id = _require_ws(workspace_id)
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at)
                VALUES (?, ?, ?, ?)
            """, (ws_id, key, str(value), now_utc))
            
            # Mirror to global settings if this is the default workspace (caps remain strictly scoped)
            default_ws = get_default_workspace_id()
            if ws_id == default_ws and not key.endswith('_cap') and key != 'restricted_user_ids':
                cursor.execute("""
                    INSERT OR REPLACE INTO settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                """, (key, str(value), now_utc))
            conn.commit()
            return str(value)


# ==============================================================================
# TRANSACTION MUTATIONS & QUERIES
# ==============================================================================

def insert_transaction_with_balance(t: Transaction) -> int:
    """
    Inserts a transaction and recalculates the balance chain atomically.
    Executes in ONE connection and ONE database transaction under LEDGER_LOCK:
      1. Validates all inputs (amount, type, UID, string lengths).
      2. Checks duplicate reference_number among live transactions in the workspace (deleted_at IS NULL).
      3. Computes occurred_at, created_at, updated_at using utc_now_iso().
      4. Inserts the transaction row with placeholder balances.
      5. Recalculates the entire ledger chain using recalculate_in_connection(conn, workspace_id).
      6. Commits the transaction (or rolls back on ANY failure, leaving balance unchanged).
    A back-dated receipt produces a correct chain.
    Does NOT export backup here.
    """
    with LEDGER_LOCK:
        from services.balance_service import recalculate_in_connection

        # Step 1: Validate inputs
        dec_amount = parse_decimal_amount(t.amount, allow_zero=False)
        t.amount = float(dec_amount)
        t.transaction_type = validate_transaction_type(t.transaction_type)
        category = validate_string_length(getattr(t, 'category', 'General') or 'General', max_length=100, field_name="Category")
        t.category = category

        raw_uid = getattr(t, 'uid', None)
        if raw_uid:
            tx_uid = validate_uid(raw_uid)
        else:
            tx_uid = uuid.uuid4().hex
        t.uid = tx_uid

        # Resolve workspace_id (fail-closed)
        from database.models import _UNSET
        raw_ws = getattr(t, 'workspace_id', None)
        if raw_ws is _UNSET:
            import os
            if os.environ.get("PAYMENT_TRACKER_ENV") == "test":
                ws_id = get_default_workspace_id()
            else:
                raise ValueError("workspace_id is required for transaction insert")
        else:
            ws_id = raw_ws

        if not ws_id:
            raise ValueError("workspace_id is required for transaction insert")
        t.workspace_id = ws_id

        t.person_name = validate_string_length(t.person_name, max_length=120, field_name="Person name")
        t.sender_name = validate_string_length(t.sender_name, max_length=120, field_name="Sender name")
        t.recipient_name = validate_string_length(t.recipient_name, max_length=120, field_name="Recipient name")
        t.reference_number = validate_string_length(t.reference_number, max_length=100, field_name="Reference number")

        # Step 2: Compute occurred_at and timestamps
        occurred_at = build_occurred_at(t.transaction_date, t.transaction_time)
        t.occurred_at = occurred_at

        # Validate date format (YYYY-MM-DD) and reject impossible dates
        if t.transaction_date:
            try:
                datetime.strptime(str(t.transaction_date).strip()[:10], "%Y-%m-%d")
            except Exception:
                raise ValueError(f"Invalid transaction_date: {t.transaction_date}")

        # Check if transaction falls into a closed/frozen month
        if t.transaction_date:
            try:
                date_str = str(t.transaction_date).strip()
                if len(date_str) >= 7 and '-' in date_str:
                    parts = date_str.split('-')
                    tx_y, tx_m = int(parts[0]), int(parts[1])
                    from services.monthly_review_service import is_month_closed
                    if is_month_closed(tx_y, tx_m, workspace_id=ws_id):
                        raise ValueError(f"Cannot add transaction to closed month {tx_y:04d}-{tx_m:02d}. Month is closed and frozen.")
            except (ValueError, TypeError) as d_err:
                if "Cannot add transaction to closed month" in str(d_err):
                    raise

        now_utc = utc_now_iso()
        created_at = getattr(t, 'created_at', None) or now_utc
        if isinstance(created_at, datetime):
            if created_at.tzinfo is None:
                from datetime import timezone
                created_at = created_at.replace(tzinfo=timezone.utc)
            created_at = created_at.isoformat()
        updated_at = now_utc

        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Step 3: Check duplicate reference among live rows in THIS workspace
            if t.reference_number:
                cursor.execute(
                    "SELECT id FROM transactions WHERE reference_number = ? AND workspace_id = ? AND deleted_at IS NULL",
                    (t.reference_number, ws_id)
                )
                dup = cursor.fetchone()
                if dup:
                    raise ValueError(f"Duplicate live reference number: {t.reference_number}")

            # Step 4: Insert row
            cursor.execute("PRAGMA table_info(transactions)")
            t_cols = [r[1] for r in cursor.fetchall()]
            has_uid_col = "telegram_user_id" in t_cols
            has_proof_cols = all(
                c in t_cols for c in ("proof_image_path", "proof_file_id", "proof_blob_name", "proof_uploaded_at")
            )
            t_user_id = getattr(t, 'telegram_user_id', None)
            p_img_path = getattr(t, 'proof_image_path', '') or ''
            p_file_id = getattr(t, 'proof_file_id', '') or ''
            p_blob_name = getattr(t, 'proof_blob_name', '') or ''
            p_uploaded_at = getattr(t, 'proof_uploaded_at', None)

            date_val = str(t.transaction_date) if t.transaction_date is not None else None
            time_val = str(t.transaction_time) if t.transaction_time is not None else None

            if has_uid_col and has_proof_cols:
                query = '''
                    INSERT INTO transactions (
                        transaction_type, amount, person_name, sender_name, recipient_name,
                        upi_id, phone_number, transaction_date, transaction_time, reference_number,
                        transaction_id, payment_app, bank_name, bank_account, payment_status,
                        category, balance_before, balance_after, ocr_text, original_image_path,
                        proof_image_path, proof_file_id, proof_blob_name, proof_uploaded_at,
                        telegram_message_id, telegram_chat_id, telegram_user_id, uid, workspace_id, deleted_at,
                        occurred_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                '''
                values = (
                    t.transaction_type, t.amount, t.person_name, t.sender_name, t.recipient_name,
                    t.upi_id, t.phone_number, date_val, time_val, t.reference_number,
                    t.transaction_id, t.payment_app, t.bank_name, t.bank_account, t.payment_status,
                    category, 0.0, 0.0, t.ocr_text, t.original_image_path,
                    p_img_path, p_file_id, p_blob_name, p_uploaded_at,
                    t.telegram_message_id, t.telegram_chat_id, t_user_id, tx_uid, ws_id, getattr(t, 'deleted_at', None),
                    occurred_at, created_at, updated_at
                )
            elif has_uid_col:
                query = '''
                    INSERT INTO transactions (
                        transaction_type, amount, person_name, sender_name, recipient_name,
                        upi_id, phone_number, transaction_date, transaction_time, reference_number,
                        transaction_id, payment_app, bank_name, bank_account, payment_status,
                        category, balance_before, balance_after, ocr_text, original_image_path,
                        telegram_message_id, telegram_chat_id, telegram_user_id, uid, workspace_id, deleted_at,
                        occurred_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                '''
                values = (
                    t.transaction_type, t.amount, t.person_name, t.sender_name, t.recipient_name,
                    t.upi_id, t.phone_number, date_val, time_val, t.reference_number,
                    t.transaction_id, t.payment_app, t.bank_name, t.bank_account, t.payment_status,
                    category, 0.0, 0.0, t.ocr_text, t.original_image_path,
                    t.telegram_message_id, t.telegram_chat_id, t_user_id, tx_uid, ws_id, getattr(t, 'deleted_at', None),
                    occurred_at, created_at, updated_at
                )
            else:
                query = '''
                    INSERT INTO transactions (
                        transaction_type, amount, person_name, sender_name, recipient_name,
                        upi_id, phone_number, transaction_date, transaction_time, reference_number,
                        transaction_id, payment_app, bank_name, bank_account, payment_status,
                        category, balance_before, balance_after, ocr_text, original_image_path,
                        telegram_message_id, telegram_chat_id, uid, workspace_id, deleted_at,
                        occurred_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                '''
                values = (
                    t.transaction_type, t.amount, t.person_name, t.sender_name, t.recipient_name,
                    t.upi_id, t.phone_number, date_val, time_val, t.reference_number,
                    t.transaction_id, t.payment_app, t.bank_name, t.bank_account, t.payment_status,
                    category, 0.0, 0.0, t.ocr_text, t.original_image_path,
                    t.telegram_message_id, t.telegram_chat_id, tx_uid, ws_id, getattr(t, 'deleted_at', None),
                    occurred_at, created_at, updated_at
                )

            try:
                cursor.execute(query, values)
            except sqlite3.IntegrityError as ie:
                raise ValueError(f"Transaction conflict or duplicate entry: {ie}") from ie
            new_id = cursor.lastrowid
            t.id = new_id

            # Step 5: Recalculate chain in this connection for the workspace
            recalculate_in_connection(conn, workspace_id=ws_id)
            increment_revision_and_mark_dirty(conn)
            cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('database_initialized', '1', ?)", (now_utc,))
            cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backup_blocked', '0', ?)", (now_utc,))
            cursor.execute("INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at) VALUES (?, 'database_initialized', '1', ?)", (ws_id, now_utc))
            cursor.execute("INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at) VALUES (?, 'backup_blocked', '0', ?)", (ws_id, now_utc))

            # Populate recalculated balances onto transaction object
            cursor.execute("SELECT balance_before, balance_after FROM transactions WHERE id = ?", (new_id,))
            b_row = cursor.fetchone()
            if b_row:
                t.balance_before = float(b_row['balance_before'])
                t.balance_after = float(b_row['balance_after'])

            # Step 6: Commit happens on exit of context manager
            return new_id

def insert_transaction(t: Transaction) -> int:
    """Inserts a new transaction into the database with decimal validation, occurred_at, and thread locking."""
    with LEDGER_LOCK:
        return insert_transaction_with_balance(t)

def get_transaction_author_id(tx_id: int | str) -> Optional[int]:
    """Retrieves the telegram_user_id who created this transaction."""
    if not tx_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(transactions)")
        cols = [r[1] for r in cursor.fetchall()]
        if "telegram_user_id" in cols:
            cursor.execute("SELECT telegram_user_id, uid FROM transactions WHERE id = ?", (tx_id,))
            row = cursor.fetchone()
            if row:
                if row['telegram_user_id']:
                    return int(row['telegram_user_id'])
                t_uid = row['uid']
                if t_uid:
                    cursor.execute("SELECT user_id FROM undo_log WHERE uid = ? ORDER BY id ASC LIMIT 1", (t_uid,))
                    u_row = cursor.fetchone()
                    if u_row and u_row['user_id']:
                        return int(u_row['user_id'])
        else:
            cursor.execute("SELECT uid FROM transactions WHERE id = ?", (tx_id,))
            row = cursor.fetchone()
            if row and row['uid']:
                cursor.execute("SELECT user_id FROM undo_log WHERE uid = ? ORDER BY id ASC LIMIT 1", (row['uid'],))
                u_row = cursor.fetchone()
                if u_row and u_row['user_id']:
                    return int(u_row['user_id'])
    return None

def can_user_modify_transaction(tx_id: int | str, user_id: int, user_role: str, workspace_id: Optional[str] = None) -> bool:
    """Evaluates whether the caller can edit or delete this transaction."""
    if workspace_id is not None:
        try:
            tid = int(tx_id)
        except (ValueError, TypeError):
            return False
        tx = get_transaction_by_id(tid, workspace_id=workspace_id)
        if not tx:
            return False
    if user_role in ('owner', 'admin'):
        return True
    if user_role == 'member':
        author_id = get_transaction_author_id(tx_id)
        if author_id is not None and int(author_id) == int(user_id):
            return True
    return False

def get_user_recent_transactions(user_id: int, workspace_id: str = None, limit: int = 6) -> list:
    """Fetches recent active transactions created by a specific user."""
    default_ws = get_default_workspace_id()
    ws_id = workspace_id or default_ws
    ws_filter = "(t.workspace_id = ? OR t.workspace_id IS NULL)" if ws_id == default_ws else "t.workspace_id = ?"
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(transactions)")
        cols = [r[1] for r in cursor.fetchall()]
        has_uid = "telegram_user_id" in cols

        if has_uid:
            cursor.execute(f"""
                SELECT DISTINCT t.* FROM transactions t
                LEFT JOIN undo_log u ON u.uid = t.uid AND u.action = 'INSERT'
                WHERE {ws_filter}
                  AND t.deleted_at IS NULL
                  AND (t.telegram_user_id = ? OR u.user_id = ?)
                ORDER BY t.occurred_at DESC, t.id DESC
                LIMIT ?
            """, (ws_id, int(user_id), int(user_id), limit))
        else:
            cursor.execute(f"""
                SELECT DISTINCT t.* FROM transactions t
                JOIN undo_log u ON u.uid = t.uid AND u.action = 'INSERT'
                WHERE {ws_filter}
                  AND t.deleted_at IS NULL
                  AND u.user_id = ?
                ORDER BY t.occurred_at DESC, t.id DESC
                LIMIT ?
            """, (ws_id, int(user_id), limit))
        return [dict(r) for r in cursor.fetchall()]

def get_transaction_by_reference(reference_number: str, workspace_id: str = None):
    """Fetches a transaction by its reference number with workspace isolation."""
    if not reference_number:
        return None
    if not workspace_id:
        import os
        if os.environ.get("PAYMENT_TRACKER_ENV") == "test":
            workspace_id = get_default_workspace_id()
        else:
            return None
    ws_id = str(workspace_id)
    default_ws = get_default_workspace_id()
    ws_filter = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE reference_number = ? AND {ws_filter} AND deleted_at IS NULL",
            (reference_number, ws_id)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

def _resolve_query_workspace_filter(workspace_id: str = None, user_id: int = None) -> tuple[str, list]:
    """
    Returns (ws_filter_sql, [ws_params]) ensuring workspace isolation.
    Personal workspace union is strictly removed; queries isolate to target workspace.
    """
    ws_id = _require_ws(workspace_id)
    default_ws = get_default_workspace_id()
    ws_filter = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
    return ws_filter, [ws_id]

def _build_user_filter(user_id: int = None):
    """Builds SQL condition and parameter tuple for isolating queries to a specific telegram_user_id."""
    if user_id is None:
        return "", []
    try:
        uid_val = int(user_id)
        from config import TELEGRAM_USER_ID
        owner_id = int(TELEGRAM_USER_ID) if TELEGRAM_USER_ID else None
        if owner_id and uid_val == owner_id:
            return "(telegram_user_id = ? OR telegram_user_id IS NULL)", [uid_val]
        else:
            return "telegram_user_id = ?", [uid_val]
    except (ValueError, TypeError):
        return "1 = 0", []

def get_recent_transactions(limit: int = 10, workspace_id: str = None, user_id: int = None):
    """Fetches recent transactions ordered by occurred_at, created_at, and id with workspace isolation and optional user filtering."""
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE {' AND '.join(conditions)} ORDER BY occurred_at DESC, created_at DESC, id DESC LIMIT ?",
            params + [limit]
        )
        return [dict(row) for row in cursor.fetchall()]

def get_transactions_by_date(target_date, workspace_id: str = None, user_id: int = None):
    """Fetches transactions for a specific date with workspace isolation and optional user filtering."""
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "transaction_date = ?", "deleted_at IS NULL"]
    params.append(str(target_date))
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE {' AND '.join(conditions)} ORDER BY occurred_at ASC, created_at ASC, id ASC",
            params
        )
        return [dict(row) for row in cursor.fetchall()]

def get_all_transactions(workspace_id: str = None, user_id: int = None):
    """Fetches all transactions for export (newest first) with workspace isolation and optional user filtering."""
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE {' AND '.join(conditions)} ORDER BY occurred_at DESC, created_at DESC, id DESC",
            params
        )
        return [dict(row) for row in cursor.fetchall()]

def get_all_transactions_asc(workspace_id: str = None, user_id: int = None):
    """Fetches all transactions in ascending order (oldest first, ID #1 first) with workspace isolation and optional user filtering."""
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE {' AND '.join(conditions)} ORDER BY occurred_at ASC, created_at ASC, id ASC",
            params
        )
        return [dict(row) for row in cursor.fetchall()]

def iter_all_transactions_asc(workspace_id: str = None, user_id: int = None):
    """Streams transactions in ascending order row-by-row using cursor fetchone iterator to prevent high memory usage."""
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT * FROM transactions WHERE {' AND '.join(conditions)} ORDER BY occurred_at ASC, created_at ASC, id ASC",
            params
        )
        while True:
            row = cursor.fetchone()
            if row is None:
                break
            yield dict(row)

def search_transactions(
    query_text: str = "",
    target_date = None,
    month: int = None,
    year: int = None,
    tx_type: str = "",
    person: str = "",
    exact_amount: float = None,
    sort_by: str = "date_desc",
    limit: int = 50,
    workspace_id: str = None,
    user_id: int = None
):
    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    
    if exact_amount is not None and float(exact_amount) > 0:
        conditions.append("amount = ?")
        params.append(float(exact_amount))

    if target_date:
        conditions.append("transaction_date = ?")
        params.append(str(target_date))
    elif month and year:
        # Canonical occurred_at month filter
        month_str = f"{year:04d}-{month:02d}"
        conditions.append("substr(COALESCE(occurred_at, transaction_date), 1, 7) = ?")
        params.append(month_str)
    elif year:
        conditions.append("substr(COALESCE(occurred_at, transaction_date), 1, 4) = ?")
        params.append(str(year))
        
    if tx_type:
        conditions.append("transaction_type = ?")
        params.append(tx_type.upper())
        
    if person:
        conditions.append("(person_name LIKE ? OR sender_name LIKE ? OR recipient_name LIKE ?)")
        p_pattern = f"%{person}%"
        params.extend([p_pattern, p_pattern, p_pattern])
        
    if query_text:
        conditions.append("(person_name LIKE ? OR sender_name LIKE ? OR recipient_name LIKE ? OR reference_number LIKE ? OR bank_name LIKE ? OR ocr_text LIKE ?)")
        q_pattern = f"%{query_text}%"
        params.extend([q_pattern, q_pattern, q_pattern, q_pattern, q_pattern, q_pattern])

    where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""
    
    # Sorting
    sort_map = {
        "date_desc": "occurred_at DESC, created_at DESC, id DESC",
        "date_asc": "occurred_at ASC, created_at ASC, id ASC",
        "amount_desc": "amount DESC, occurred_at DESC",
        "amount_asc": "amount ASC, occurred_at ASC",
        "created_desc": "created_at DESC, id DESC"
    }
    order_clause = sort_map.get(sort_by, "occurred_at DESC, created_at DESC")
    
    sql = f"SELECT * FROM transactions {where_clause} ORDER BY {order_clause} LIMIT ?"
    params.append(limit)
    
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]

def get_monthly_summary(year: int, month: int, workspace_id: str = None, user_id: int = None):
    """Calculates summary statistics for a given month with Decimal precision, workspace isolation, and optional user filtering."""
    month_str = f"{year:04d}-{month:02d}"
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id, user_id)
    u_sql, u_params = _build_user_filter(user_id)
    u_clause = f"AND {u_sql}" if u_sql else ""
    
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT 
                transaction_type,
                COUNT(*) as count,
                SUM(amount) as total_amount
            FROM transactions 
            WHERE substr(COALESCE(occurred_at, transaction_date), 1, 7) = ? 
              AND {ws_filter}
              AND deleted_at IS NULL
              {u_clause}
            GROUP BY transaction_type
        """, [month_str] + ws_params + u_params)
        rows = cursor.fetchall()
        
        dec_sent = Decimal('0.00')
        dec_received = Decimal('0.00')
        tx_count = 0
        
        for r in rows:
            tx_count += r['count']
            amt = Decimal(str(r['total_amount'] or '0.00')).quantize(CENT)
            if r['transaction_type'] == 'SENT':
                dec_sent = amt
            elif r['transaction_type'] == 'RECEIVED':
                dec_received = amt
                
        # Top recipient (most money sent to)
        cursor.execute(f"""
            SELECT person_name, SUM(amount) as total
            FROM transactions
            WHERE substr(COALESCE(occurred_at, transaction_date), 1, 7) = ? 
              AND {ws_filter}
              AND transaction_type = 'SENT' AND person_name != '' AND deleted_at IS NULL
              {u_clause}
            GROUP BY person_name
            ORDER BY total DESC LIMIT 1
        """, [month_str] + ws_params + u_params)
        top_sent_row = cursor.fetchone()
        top_recipient = dict(top_sent_row) if top_sent_row else None
        
        return {
            'year': year,
            'month': month,
            'total_sent': float(dec_sent),
            'total_received': float(dec_received),
            'net_savings': float(dec_received - dec_sent),
            'tx_count': tx_count,
            'top_recipient': top_recipient
        }

def get_transaction_by_id(tx_id: int, workspace_id: str):
    """Fetches a transaction by its ID (live only), strictly scoped to workspace."""
    if not workspace_id or not str(workspace_id).strip():
        return None
    ws_id = str(workspace_id).strip()
    default_ws = get_default_workspace_id()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        if ws_id == default_ws:
            cursor.execute(
                "SELECT * FROM transactions WHERE id = ? AND deleted_at IS NULL AND (workspace_id = ? OR workspace_id IS NULL)",
                (tx_id, ws_id)
            )
        else:
            cursor.execute(
                "SELECT * FROM transactions WHERE id = ? AND deleted_at IS NULL AND workspace_id = ?",
                (tx_id, ws_id)
            )
        row = cursor.fetchone()
        return dict(row) if row else None

def get_transaction_by_uid(uid: str, workspace_id: str, live_only: bool = False):
    """Fetches a transaction by its permanent UID (live or deleted, or live only if requested), strictly scoped to workspace."""
    if not uid or not workspace_id or not str(workspace_id).strip():
        return None
    ws_id = str(workspace_id).strip()
    valid_uid = validate_uid(uid)
    default_ws = get_default_workspace_id()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        conditions = ["uid = ?"]
        params = [valid_uid]
        if live_only:
            conditions.append("deleted_at IS NULL")
        if ws_id == default_ws:
            conditions.append("(workspace_id = ? OR workspace_id IS NULL)")
            params.append(ws_id)
        else:
            conditions.append("workspace_id = ?")
            params.append(ws_id)
        where_clause = " AND ".join(conditions)
        cursor.execute(f"SELECT * FROM transactions WHERE {where_clause}", params)
        row = cursor.fetchone()
        return dict(row) if row else None

def get_live_transaction_by_uid(uid: str, workspace_id: str):
    """Fetches an active, non-deleted transaction by permanent UID, strictly scoped to workspace."""
    return get_transaction_by_uid(uid, workspace_id=workspace_id, live_only=True)

ALLOWED_UPDATE_COLUMNS = {
    'amount', 'transaction_type', 'person_name', 'sender_name', 'recipient_name',
    'payment_app', 'transaction_date', 'transaction_time', 'bank_name',
    'reference_number', 'category', 'payment_status',
    'occurred_at', 'ocr_text',
    'original_image_path', 'proof_image_path', 'proof_file_id', 'proof_blob_name', 'proof_uploaded_at'
}

def update_transaction(tx_id: int, updates: dict, workspace_id: str) -> bool:
    """Updates specific fields of an active transaction with validation, occurred_at recalculation, and thread locking."""
    if not updates or not workspace_id or not str(workspace_id).strip():
        return False

    # Enforce whitelist of allowed columns (UID is strictly immutable)
    for key in updates.keys():
        if key not in ALLOWED_UPDATE_COLUMNS:
            raise ValueError(f"Disallowed column in updates: '{key}'. Allowed columns are: {sorted(ALLOWED_UPDATE_COLUMNS)}")

    with LEDGER_LOCK:
        from services.balance_service import recalculate_in_connection

        validated_updates = dict(updates)
        if 'amount' in validated_updates:
            validated_updates['amount'] = float(parse_decimal_amount(validated_updates['amount'], allow_zero=False))
        if 'transaction_type' in validated_updates:
            validated_updates['transaction_type'] = validate_transaction_type(validated_updates['transaction_type'])
        if 'person_name' in validated_updates:
            validated_updates['person_name'] = validate_string_length(validated_updates['person_name'], max_length=120, field_name="Person name")
        if 'sender_name' in validated_updates:
            validated_updates['sender_name'] = validate_string_length(validated_updates['sender_name'], max_length=120, field_name="Sender name")
        if 'recipient_name' in validated_updates:
            validated_updates['recipient_name'] = validate_string_length(validated_updates['recipient_name'], max_length=120, field_name="Recipient name")
        if 'reference_number' in validated_updates:
            validated_updates['reference_number'] = validate_string_length(validated_updates['reference_number'], max_length=100, field_name="Reference number")
        if 'category' in validated_updates:
            validated_updates['category'] = validate_string_length(validated_updates['category'], max_length=100, field_name="Category")
            
        with get_db_connection() as conn:
            cursor = conn.cursor()

            # Ensure the row is active/live (deleted_at IS NULL)
            cursor.execute("SELECT id, transaction_date, transaction_time, workspace_id FROM transactions WHERE id = ? AND deleted_at IS NULL", (tx_id,))
            cur_row = cursor.fetchone()
            if not cur_row:
                return False

            default_ws = get_default_workspace_id()
            row_ws = cur_row['workspace_id'] or default_ws
            ws_filter = str(workspace_id).strip()
            if row_ws != ws_filter:
                return False

            ws_id = row_ws

            # Check if current transaction or updated transaction falls into a closed/frozen month
            from services.monthly_review_service import is_month_closed
            old_date = cur_row['transaction_date']
            if old_date and len(str(old_date).strip()) >= 7 and '-' in str(old_date):
                parts = str(old_date).split('-')
                oy, om = int(parts[0]), int(parts[1])
                if is_month_closed(oy, om, workspace_id=ws_id):
                    raise ValueError(f"Cannot edit transaction in closed month {oy:04d}-{om:02d}. Month is closed and frozen.")
            if 'transaction_date' in validated_updates:
                new_date = str(validated_updates['transaction_date']).strip()
                if len(new_date) >= 7 and '-' in new_date:
                    parts = new_date.split('-')
                    ny, nm = int(parts[0]), int(parts[1])
                    if is_month_closed(ny, nm, workspace_id=ws_id):
                        raise ValueError(f"Cannot move transaction into closed month {ny:04d}-{nm:02d}. Month is closed and frozen.")

            # If transaction_date or transaction_time changed, recalculate occurred_at
            if 'transaction_date' in validated_updates or 'transaction_time' in validated_updates:
                new_date = validated_updates.get('transaction_date', cur_row['transaction_date'])
                new_time = validated_updates.get('transaction_time', cur_row['transaction_time'])
                validated_updates['occurred_at'] = build_occurred_at(new_date, new_time)

            now_utc = utc_now_iso()
            validated_updates['updated_at'] = now_utc

            set_clause = ", ".join([f"{k} = ?" for k in validated_updates.keys()])
            values = list(validated_updates.values()) + [tx_id]
            cursor.execute(f"UPDATE transactions SET {set_clause} WHERE id = ? AND deleted_at IS NULL", values)
            success = cursor.rowcount > 0

            # If balance-impacting fields changed, recalculate the chain in this connection
            balance_fields = {'amount', 'transaction_type', 'transaction_date', 'transaction_time', 'occurred_at'}
            if any(f in validated_updates for f in balance_fields):
                recalculate_in_connection(conn, workspace_id=ws_id)

            if success:
                increment_revision_and_mark_dirty(conn)

            conn.commit()
            return success

def delete_transaction(tx_id: int, workspace_id: str) -> bool:
    """
    Soft-deletes a transaction by setting deleted_at and updated_at using utc_now_iso().
    Preserves permanent uid and recalculates balance chain over remaining live rows
    all in one database transaction under LEDGER_LOCK.
    """
    if not workspace_id or not str(workspace_id).strip():
        return False
    with LEDGER_LOCK:
        from services.balance_service import recalculate_in_connection
        now_utc = utc_now_iso()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT workspace_id, transaction_date FROM transactions WHERE id = ? AND deleted_at IS NULL", (tx_id,))
            row = cursor.fetchone()
            if not row:
                return False
            default_ws = get_default_workspace_id()
            row_ws = row['workspace_id'] or default_ws
            ws_filter = str(workspace_id).strip()
            if row_ws != ws_filter:
                return False
            ws_id = row_ws

            from services.monthly_review_service import is_month_closed
            tx_date = row['transaction_date']
            if tx_date and len(str(tx_date).strip()) >= 7 and '-' in str(tx_date):
                try:
                    parts = str(tx_date).split('-')
                    dy, dm = int(parts[0]), int(parts[1])
                    if is_month_closed(dy, dm, workspace_id=ws_id):
                        raise ValueError(f"Cannot delete transaction in closed month {dy:04d}-{dm:02d}. Month is closed and frozen.")
                except ValueError as ve:
                    if "Cannot delete transaction in closed month" in str(ve):
                        raise
                    # Ignore date formatting errors on corrupt rows so they can be deleted

            cursor.execute(
                "UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
                (now_utc, now_utc, tx_id)
            )
            deleted = (cursor.rowcount == 1)

            if deleted:
                recalculate_in_connection(conn, workspace_id=ws_id)
                increment_revision_and_mark_dirty(conn)

            conn.commit()
            return deleted

def delete_transaction_by_uid(uid: str, workspace_id: str) -> bool:
    """
    Soft-deletes a transaction by permanent uid under LEDGER_LOCK in one database transaction.
    Recalculates balance chain over live rows. Does not purge tombstones.
    """
    if not uid or not workspace_id or not str(workspace_id).strip():
        return False
    with LEDGER_LOCK:
        from services.balance_service import recalculate_in_connection
        now_utc = utc_now_iso()
        valid_uid = validate_uid(uid)
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT workspace_id, transaction_date FROM transactions WHERE uid = ? AND deleted_at IS NULL", (valid_uid,))
            row = cursor.fetchone()
            if not row:
                return False
            default_ws = get_default_workspace_id()
            row_ws = row['workspace_id'] or default_ws
            ws_filter = str(workspace_id).strip()
            if row_ws != ws_filter:
                return False
            ws_id = row_ws

            from services.monthly_review_service import is_month_closed
            tx_date = row['transaction_date']
            if tx_date and len(str(tx_date).strip()) >= 7 and '-' in str(tx_date):
                parts = str(tx_date).split('-')
                dy, dm = int(parts[0]), int(parts[1])
                if is_month_closed(dy, dm, workspace_id=ws_id):
                    raise ValueError(f"Cannot delete transaction in closed month {dy:04d}-{dm:02d}. Month is closed and frozen.")

            cursor.execute(
                "UPDATE transactions SET deleted_at = ?, updated_at = ? WHERE uid = ? AND deleted_at IS NULL",
                (now_utc, now_utc, valid_uid)
            )
            deleted = (cursor.rowcount == 1)


            if deleted:
                recalculate_in_connection(conn, workspace_id=ws_id)
                increment_revision_and_mark_dirty(conn)

            conn.commit()
            return deleted

def restore_soft_deleted_transaction(uid: str = None, tx_id: int = None) -> bool:
    """
    Restores a soft-deleted transaction by setting deleted_at = NULL and updated_at = utc_now_iso()
    WHERE uid = ? AND deleted_at IS NOT NULL.
    Returns success only if exactly one row changed, then recalculates the chain under LEDGER_LOCK.
    """
    if not uid and not tx_id:
        return False
    with LEDGER_LOCK:
        from services.balance_service import recalculate_in_connection
        now_utc = utc_now_iso()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            target_uid = uid
            if not target_uid and tx_id:
                cursor.execute("SELECT uid, workspace_id FROM transactions WHERE id = ?", (tx_id,))
                row = cursor.fetchone()
                if not row or not row['uid'] or not row['workspace_id']:
                    return False
                target_uid = row['uid']
                ws_id = str(row['workspace_id'])
            else:
                cursor.execute("SELECT workspace_id FROM transactions WHERE uid = ?", (target_uid,))
                row = cursor.fetchone()
                if not row or not row['workspace_id']:
                    return False
                ws_id = str(row['workspace_id'])

            valid_uid = validate_uid(target_uid)
            cursor.execute(
                "UPDATE transactions SET deleted_at = NULL, updated_at = ? WHERE uid = ? AND deleted_at IS NOT NULL",
                (now_utc, valid_uid)
            )
            restored = (cursor.rowcount == 1)

            if restored:
                recalculate_in_connection(conn, workspace_id=ws_id)
                increment_revision_and_mark_dirty(conn)

            conn.commit()
            return restored

def update_balance_setting(new_balance: float, workspace_id: str = None):
    """Updates the current balance in workspace_settings and settings under LEDGER_LOCK."""
    ws_id = _require_ws(workspace_id)
    with LEDGER_LOCK:
        dec_bal = parse_decimal_amount(new_balance, allow_zero=True) if new_balance >= 0 else round(float(new_balance), 2)
        bal_str = str(float(dec_bal)) if hasattr(dec_bal, '__float__') else str(round(float(new_balance), 2))
        now_utc = utc_now_iso()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            default_ws = get_default_workspace_id()
            if ws_id == default_ws:
                cursor.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('current_balance', ?, ?)", (bal_str, now_utc))
            cursor.execute("INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at) VALUES (?, 'current_balance', ?, ?)", (ws_id, bal_str, now_utc))
            increment_revision_and_mark_dirty(conn)
            conn.commit()

def get_balance_setting(workspace_id: str = None) -> float:
    """Gets the current balance from workspace_settings (with settings fallback)."""
    val = get_workspace_setting(workspace_id, 'current_balance')
    try:
        return float(val) if val is not None else 0.0
    except (ValueError, TypeError):
        return 0.0

def get_budget_setting(workspace_id: str = None) -> float:
    """Gets the monthly budget limit from workspace_settings (with settings fallback)."""
    val = get_workspace_setting(workspace_id, 'monthly_budget')
    try:
        return float(val) if val is not None else 0.0
    except (ValueError, TypeError):
        return 0.0

def set_budget_setting(amount: float, workspace_id: str = None):
    """Sets the monthly budget limit in workspace_settings and settings under LEDGER_LOCK."""
    dec_amount = parse_decimal_amount(amount, allow_zero=True)
    set_workspace_setting(workspace_id, 'monthly_budget', str(float(dec_amount)))

def get_model_setting() -> str:
    """Gets the user-selected preferred Gemini model from settings ('AUTO' by default)."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'preferred_gemini_model'")
        row = cursor.fetchone()
        return str(row['value']).strip() if row and row['value'] else "AUTO"

def set_model_setting(model_name: str) -> None:
    """Persists the preferred Gemini model in settings under LEDGER_LOCK."""
    with LEDGER_LOCK:
        clean_model = (model_name or "AUTO").strip()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('preferred_gemini_model', ?, ?)",
                (clean_model, utc_now_iso())
            )
            conn.commit()

def get_monthly_spending(year: int, month: int, workspace_id: str = None) -> float:
    """Gets the total SENT amount for a given month with workspace isolation."""
    month_str = f"{year:04d}-{month:02d}"
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT SUM(amount) as total
            FROM transactions
            WHERE substr(COALESCE(occurred_at, transaction_date), 1, 7) = ? 
              AND {ws_filter}
              AND transaction_type = 'SENT' AND deleted_at IS NULL
        """, [month_str] + ws_params)
        row = cursor.fetchone()
        return float(row['total']) if (row and row['total'] is not None) else 0.0

def get_category_summary(year: int, month: int, workspace_id: str = None):
    """Gets breakdown of spending (SENT) and income (RECEIVED) by category for a month with workspace isolation."""
    month_str = f"{year:04d}-{month:02d}"
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT 
                category,
                transaction_type,
                COUNT(*) as count,
                SUM(amount) as total_amount
            FROM transactions
            WHERE substr(COALESCE(occurred_at, transaction_date), 1, 7) = ? 
              AND {ws_filter}
              AND deleted_at IS NULL
            GROUP BY category, transaction_type
            ORDER BY total_amount DESC
        """, [month_str] + ws_params)
        return [dict(row) for row in cursor.fetchall()]

def get_daily_summary_stats(target_date_str: str, workspace_id: str = None):
    """Calculates summary statistics for a specific date (YYYY-MM-DD) with Decimal precision and workspace isolation."""
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT 
                transaction_type,
                COUNT(*) as count,
                SUM(amount) as total_amount
            FROM transactions 
            WHERE transaction_date = ? 
              AND {ws_filter}
              AND deleted_at IS NULL
            GROUP BY transaction_type
        """, [str(target_date_str)] + ws_params)
        rows = cursor.fetchall()
        
        dec_sent = Decimal('0.00')
        dec_received = Decimal('0.00')
        tx_count = 0
        
        for r in rows:
            tx_count += r['count']
            amt = Decimal(str(r['total_amount'] or '0.00')).quantize(CENT)
            if r['transaction_type'] == 'SENT':
                dec_sent = amt
            elif r['transaction_type'] == 'RECEIVED':
                dec_received = amt
                
        # Get list of transactions for the day
        cursor.execute(f"""
            SELECT id, transaction_type, amount, person_name, category, payment_app, transaction_time, balance_after
            FROM transactions
            WHERE transaction_date = ? 
              AND {ws_filter}
              AND deleted_at IS NULL
            ORDER BY id ASC
        """, [str(target_date_str)] + ws_params)
        transactions = [dict(row) for row in cursor.fetchall()]
        
        return {
            'date': str(target_date_str),
            'total_sent': float(dec_sent),
            'total_received': float(dec_received),
            'net_change': float(dec_received - dec_sent),
            'tx_count': tx_count,
            'transactions': transactions
        }

def get_cafeteria_transactions(limit: int = 50, workspace_id: str = None):
    """Fetches transactions related to Vikraman Nair / Cafeteria with workspace isolation."""
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT * FROM transactions 
            WHERE (lower(person_name) LIKE '%vikraman%' 
               OR lower(person_name) LIKE '%cafeteria%' 
               OR lower(person_name) LIKE '%canteen%'
               OR lower(upi_id) LIKE '%vikraman%')
               AND {ws_filter}
               AND deleted_at IS NULL
            ORDER BY transaction_date DESC, id DESC
            LIMIT ?
        """, ws_params + [limit])
        return [dict(row) for row in cursor.fetchall()]


# --- Payee Category Memory ---

def get_payee_category(payee_name: str, workspace_id: str = None) -> str | None:
    """Retrieves remembered category for a payee if available with workspace isolation."""
    if not payee_name or not payee_name.strip():
        return None
    ws_id = _require_ws(workspace_id)
    normalized = payee_name.strip().lower()
    default_ws = get_default_workspace_id()
    ws_filter = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT category FROM payee_categories 
            WHERE lower(payee_name) = ? AND {ws_filter}
            ORDER BY updated_at DESC LIMIT 1
        """, (normalized, ws_id))
        row = cursor.fetchone()
        if row:
            return row['category']
        # Also check existing transactions history as fallback
        cursor.execute(f"""
            SELECT category FROM transactions 
            WHERE lower(person_name) = ? 
              AND {ws_filter}
              AND category IS NOT NULL AND category != 'General' AND deleted_at IS NULL
            ORDER BY id DESC LIMIT 1
        """, (normalized, ws_id))
        t_row = cursor.fetchone()
        return t_row['category'] if t_row else None

def remember_payee_category(payee_name: str, category: str, workspace_id: str = None):
    """Upserts payee -> category preference in payee_categories with workspace isolation."""
    if not payee_name or not category or not payee_name.strip():
        return
    ws_id = _require_ws(workspace_id)
    normalized = payee_name.strip().lower()
    now_utc = utc_now_iso()
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO payee_categories (workspace_id, payee_name, category, updated_at)
            VALUES (?, ?, ?, ?)
        """, (ws_id, normalized, category, now_utc))
        conn.commit()


# --- Duplicate Detection ---

def find_potential_duplicate(
    amount: float,
    reference_number: str = None,
    person_name: str = None,
    tx_date: str = None,
    workspace_id: str = None
):
    """Checks if a similar transaction already exists strictly within the target workspace (by reference number or amount/payee/date)."""
    if not workspace_id:
        return None
    ws_id = str(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        
        # Check by reference number first (strongest indicator)
        if reference_number and len(str(reference_number).strip()) > 3:
            clean_ref = str(reference_number).strip()
            cursor.execute("""
                SELECT * FROM transactions 
                WHERE reference_number = ? 
                  AND workspace_id = ?
                  AND deleted_at IS NULL 
                ORDER BY id DESC LIMIT 1
            """, (clean_ref, ws_id))
            row = cursor.fetchone()
            if row:
                res = dict(row)
                res['match_reason'] = f"same ref …{clean_ref[-4:]}"
                return res
        
        # Check by amount and person within same date or near date
        if amount and amount > 0:
            if person_name and person_name.strip():
                clean_person = person_name.strip().lower()
                if tx_date:
                    cursor.execute("""
                        SELECT * FROM transactions 
                        WHERE abs(amount - ?) < 0.01 
                          AND lower(person_name) LIKE ?
                          AND abs(julianday(transaction_date) - julianday(?)) <= 2
                          AND workspace_id = ?
                          AND deleted_at IS NULL
                        ORDER BY id DESC LIMIT 1
                    """, (float(amount), f"%{clean_person}%", tx_date, ws_id))
                else:
                    cursor.execute("""
                        SELECT * FROM transactions 
                        WHERE abs(amount - ?) < 0.01 
                          AND lower(person_name) LIKE ?
                          AND workspace_id = ?
                          AND deleted_at IS NULL
                        ORDER BY id DESC LIMIT 1
                    """, (float(amount), f"%{clean_person}%", ws_id))
                row = cursor.fetchone()
                if row:
                    res = dict(row)
                    res['match_reason'] = f"same amount ₹{amount:.0f} to {res.get('person_name')}"
                    return res
        return None


# --- Top Payees & Daily Series ---

def get_top_payees(limit: int = 5, year: int = None, month: int = None, workspace_id: str = None):
    """Fetches top payees by total spent with workspace isolation."""
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        query = f"""
            SELECT 
                person_name,
                SUM(amount) as total_amount,
                COUNT(*) as count,
                MAX(category) as primary_category
            FROM transactions
            WHERE transaction_type = 'SENT' 
              AND person_name IS NOT NULL 
              AND TRIM(person_name) != ''
              AND person_name != 'Unknown'
              AND {ws_filter}
              AND deleted_at IS NULL
        """
        params = list(ws_params)
        if year and month:
            query += " AND substr(COALESCE(occurred_at, transaction_date), 1, 7) = ?"
            params.append(f"{year:04d}-{month:02d}")
        elif year:
            query += " AND substr(COALESCE(occurred_at, transaction_date), 1, 4) = ?"
            params.append(str(year))
            
        query += " GROUP BY person_name ORDER BY total_amount DESC LIMIT ?"
        params.append(limit)
        
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]

def get_daily_spend_series(year: int, month: int, workspace_id: str = None):
    """Returns daily spending and income series for a month for charts and heatmaps with workspace isolation."""
    month_str = f"{year:04d}-{month:02d}"
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT 
                transaction_date as date,
                SUM(CASE WHEN transaction_type = 'SENT' THEN amount ELSE 0 END) as spent,
                SUM(CASE WHEN transaction_type = 'RECEIVED' THEN amount ELSE 0 END) as received,
                COUNT(*) as count
            FROM transactions
            WHERE substr(COALESCE(occurred_at, transaction_date), 1, 7) = ? 
              AND {ws_filter}
              AND deleted_at IS NULL
            GROUP BY transaction_date
            ORDER BY transaction_date ASC
        """, [month_str] + ws_params)
        return [dict(row) for row in cursor.fetchall()]

def get_month_comparison_stats(year: int, month: int, workspace_id: str = None):
    """Calculates current month totals and previous month totals for month-over-month deltas with workspace isolation."""
    current_summary = get_monthly_summary(year, month, workspace_id=workspace_id)
    
    # Previous month calculation
    if month == 1:
        prev_year = year - 1
        prev_month = 12
    else:
        prev_year = year
        prev_month = month - 1
        
    prev_summary = get_monthly_summary(prev_year, prev_month, workspace_id=workspace_id)
    
    def calc_delta(curr, prev):
        if prev > 0:
            pct = ((curr - prev) / prev) * 100
            diff = curr - prev
            return {'diff': diff, 'pct': round(pct, 1), 'direction': 'up' if diff > 0 else ('down' if diff < 0 else 'flat')}
        elif curr > 0:
            return {'diff': curr, 'pct': 100.0, 'direction': 'up'}
        return {'diff': 0.0, 'pct': 0.0, 'direction': 'flat'}

    return {
        'current': current_summary,
        'previous': prev_summary,
        'prev_period': f"{prev_year:04d}-{prev_month:02d}",
        'spent_delta': calc_delta(current_summary['total_sent'], prev_summary['total_sent']),
        'received_delta': calc_delta(current_summary['total_received'], prev_summary['total_received']),
        'net_delta': calc_delta(current_summary['net_savings'], prev_summary['net_savings'])
    }

def get_transactions_paginated(
    page: int = 1,
    page_size: int = 25,
    search: str = None,
    category: str = None,
    tx_type: str = None,
    transaction_type: str = None,
    year: int = None,
    month: int = None,
    sort_by: str = "date_desc",
    workspace_id: str = None,
    user_id: int = None
):
    """Fetches paginated transactions with optional filters, customizable sorting, safe bounds, workspace isolation, and user filtering."""
    try:
        page = max(1, int(page or 1))
    except (ValueError, TypeError):
        page = 1
        
    try:
        page_size = max(1, min(int(page_size or 25), 200))
    except (ValueError, TypeError):
        page_size = 25

    ws_filter, params = _resolve_query_workspace_filter(workspace_id, user_id)
    conditions = [ws_filter, "deleted_at IS NULL"]
    
    u_sql, u_params = _build_user_filter(user_id)
    if u_sql:
        conditions.append(u_sql)
        params.extend(u_params)
    
    if search and search.strip():
        clean_search = search.strip()[:100]
        s = f"%{clean_search}%"
        conditions.append("(person_name LIKE ? OR category LIKE ? OR reference_number LIKE ? OR payment_app LIKE ?)")
        params.extend([s, s, s, s])
        
    if category and category.strip() and category.lower() != 'all':
        conditions.append("category = ?")
        params.append(category.strip()[:100])
        
    effective_type = (tx_type or transaction_type or "").strip().upper()
    if effective_type and effective_type != "ALL":
        if effective_type in ('SENT', 'RECEIVED', 'TRANSFER'):
            conditions.append("transaction_type = ?")
            params.append(effective_type)
        else:
            raise ValueError(f"Invalid transaction type filter: '{effective_type}'")
        
    if year and month:
        if not (1900 <= int(year) <= 2200):
            raise ValueError(f"Year out of range: {year}")
        if not (1 <= int(month) <= 12):
            raise ValueError(f"Month out of range: {month}")
        conditions.append("substr(COALESCE(occurred_at, transaction_date), 1, 7) = ?")
        params.append(f"{int(year):04d}-{int(month):02d}")
    elif year:
        if not (1900 <= int(year) <= 2200):
            raise ValueError(f"Year out of range: {year}")
        conditions.append("substr(COALESCE(occurred_at, transaction_date), 1, 4) = ?")
        params.append(str(int(year)))
    elif month:
        if not (1 <= int(month) <= 12):
            raise ValueError(f"Month out of range: {month}")
        conditions.append("strftime('%m', transaction_date) = ?")
        params.append(f"{int(month):02d}")
        
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    
    sort_map = {
        "date_desc": "occurred_at DESC, created_at DESC, id DESC",
        "date_asc": "occurred_at ASC, created_at ASC, id ASC",
        "id_desc": "id DESC, created_at DESC",
        "id_asc": "id ASC, created_at ASC",
        "created_desc": "created_at DESC, id DESC",
        "created_asc": "created_at ASC, id ASC",
        "amount_desc": "amount DESC, occurred_at DESC",
        "amount_asc": "amount ASC, occurred_at ASC",
    }
    order_clause = sort_map.get((sort_by or "date_desc").lower(), "occurred_at DESC, created_at DESC, id DESC")

    with get_db_connection() as conn:
        cursor = conn.cursor()
        # Count total matching
        cursor.execute(f"SELECT COUNT(*) as total FROM transactions {where_clause}", params)
        total_count = cursor.fetchone()['total']
        
        # Paginated items
        offset = (page - 1) * page_size
        paginated_params = params + [page_size, offset]
        cursor.execute(f"""
            SELECT * FROM transactions 
            {where_clause}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
        """, paginated_params)
        items = [dict(r) for r in cursor.fetchall()]
        
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        return {
            'transactions': items,
            'total_count': total_count,
            'page': page,
            'page_size': page_size,
            'total_pages': total_pages
        }

def get_contact_ledger(workspace_id: str = None):
    """Aggregates all transactions by contact/payee with workspace isolation."""
    ws_filter, ws_params = _resolve_query_workspace_filter(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f"""
            SELECT 
                person_name,
                COUNT(*) as total_transactions,
                SUM(CASE WHEN transaction_type = 'SENT' THEN amount ELSE 0 END) as total_sent,
                SUM(CASE WHEN transaction_type = 'RECEIVED' THEN amount ELSE 0 END) as total_received,
                MAX(transaction_date) as last_transaction_date,
                MAX(category) as primary_category
            FROM transactions
            WHERE person_name IS NOT NULL AND TRIM(person_name) != '' AND person_name != 'Unknown' 
              AND {ws_filter}
              AND deleted_at IS NULL
            GROUP BY lower(TRIM(person_name))
            ORDER BY (SUM(CASE WHEN transaction_type = 'SENT' THEN amount ELSE 0 END) + SUM(CASE WHEN transaction_type = 'RECEIVED' THEN amount ELSE 0 END)) DESC
        """, ws_params)
        rows = cursor.fetchall()
        contacts = []
        for r in rows:
            sent = float(r['total_sent'] or 0.0)
            received = float(r['total_received'] or 0.0)
            contacts.append({
                'name': r['person_name'],
                'tx_count': r['total_transactions'],
                'total_sent': sent,
                'total_received': received,
                'net_balance': received - sent, # Positive means they gave you more than you gave them
                'last_date': r['last_transaction_date'],
                'category': r['primary_category'] or 'General'
            })
        return contacts


def save_pending_receipt(pending_id: str, transaction, workspace_id: Optional[str] = None) -> None:
    """Persists a pending receipt transaction in SQLite so it survives bot reboots/restarts."""
    import json
    from datetime import date, datetime
    from decimal import Decimal
    from database.models import _UNSET

    raw_ws = workspace_id or getattr(transaction, 'workspace_id', None)
    if raw_ws is _UNSET:
        import os
        if os.environ.get("PAYMENT_TRACKER_ENV") == "test":
            ws_id = get_default_workspace_id()
        else:
            raise ValueError("workspace_id is required for save_pending_receipt")
    else:
        ws_id = raw_ws

    if not ws_id:
        raise ValueError("workspace_id is required for save_pending_receipt")

    d = {}
    for k, v in transaction.__dict__.items():
        if v is _UNSET:
            d[k] = None
        elif isinstance(v, (datetime, date)):
            d[k] = v.isoformat()
        elif isinstance(v, Decimal):
            d[k] = float(v)
        else:
            d[k] = v
    if ws_id:
        d['workspace_id'] = ws_id

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO pending_receipts (pending_id, data_json, created_at, workspace_id) VALUES (?, ?, CURRENT_TIMESTAMP, ?)",
            (pending_id, json.dumps(d), ws_id)
        )
        cursor.execute("DELETE FROM pending_receipts WHERE created_at < datetime('now', '-7 days')")
        conn.commit()


def get_pending_receipt(pending_id: str, workspace_id: Optional[str] = None):
    """Retrieves a persisted pending receipt transaction from SQLite with fail-closed workspace isolation."""
    import json
    from datetime import date, datetime
    from database.models import Transaction

    ws_id = _require_ws(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        default_ws = get_default_workspace_id()
        ws_filter = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
        cursor.execute(
            f"SELECT data_json, workspace_id FROM pending_receipts WHERE pending_id = ? AND {ws_filter}",
            (pending_id, ws_id)
        )
        row = cursor.fetchone()
        if not row:
            return None

        try:
            d = json.loads(row['data_json'])
            t = Transaction()
            for k, v in d.items():
                if hasattr(t, k):
                    if k == 'transaction_date' and v and isinstance(v, str):
                        try:
                            setattr(t, k, date.fromisoformat(v[:10]))
                        except Exception:
                            setattr(t, k, None)
                    elif k in ('deleted_at', 'created_at', 'updated_at') and v and isinstance(v, str):
                        try:
                            setattr(t, k, datetime.fromisoformat(v))
                        except Exception:
                            setattr(t, k, None)
                    else:
                        setattr(t, k, v)
            if hasattr(t, 'workspace_id') and not t.workspace_id:
                t.workspace_id = row['workspace_id'] or ws_id
            return t
        except Exception as e:
            logger.error(f"Error parsing pending receipt {pending_id}: {e}")
            return None


def delete_pending_receipt(pending_id: str, workspace_id: Optional[str] = None) -> None:
    """Deletes a pending receipt transaction from SQLite with fail-closed workspace isolation."""
    ws_id = _require_ws(workspace_id)
    with get_db_connection() as conn:
        cursor = conn.cursor()
        default_ws = get_default_workspace_id()
        ws_filter = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
        cursor.execute(
            f"DELETE FROM pending_receipts WHERE pending_id = ? AND {ws_filter}",
            (pending_id, ws_id)
        )
        conn.commit()


def migrate_workspace_chat_id(old_chat_id: int | str, new_chat_id: int | str) -> bool:
    """
    Handles Telegram group -> supergroup chat migration.
    Updates the workspace's chat_id and sets chat_type to 'supergroup'
    while preserving all transactions, memberships, and configurations.
    """
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, chat_id, title FROM workspaces WHERE chat_id = ?", (int(old_chat_id),))
            ws = cursor.fetchone()
            if not ws:
                logger.warning(f"Workspace with chat_id={old_chat_id} not found for migration to {new_chat_id}")
                return False
            now_utc = utc_now_iso()
            cursor.execute(
                "UPDATE workspaces SET chat_id = ?, chat_type = 'supergroup', updated_at = ? WHERE chat_id = ?",
                (int(new_chat_id), now_utc, int(old_chat_id))
            )
            # Update any chat_id references in undo_log and payment_messages
            cursor.execute("UPDATE undo_log SET chat_id = ? WHERE chat_id = ?", (int(new_chat_id), int(old_chat_id)))
            cursor.execute("UPDATE payment_messages SET chat_id = ? WHERE chat_id = ?", (str(new_chat_id), str(old_chat_id)))
            conn.commit()
            from utils.telemetry import increment_metric
            increment_metric("chat_migrations")
            logger.info(f"Successfully migrated workspace {ws['id']} ('{ws['title']}') from chat_id {old_chat_id} to {new_chat_id}")
            return True


def get_active_workspaces() -> list:
    """Returns all active workspaces."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, chat_id, chat_type, title, is_active, created_at, updated_at FROM workspaces WHERE is_active = 1")
        return [RowDict(row) for row in cursor.fetchall()]


def has_transaction_proof(tx: Any) -> bool:
    """Returns True if a transaction dict or object has any attached proof screenshot reference."""
    if not tx:
        return False
    if isinstance(tx, dict):
        return bool(tx.get('proof_image_path') or tx.get('proof_file_id') or tx.get('proof_blob_name'))
    return bool(
        getattr(tx, 'proof_image_path', None)
        or getattr(tx, 'proof_file_id', None)
        or getattr(tx, 'proof_blob_name', None)
    )


def attach_proof_to_transaction(
    tx_id: int,
    workspace_id: str,
    proof_image_path: str = "",
    proof_file_id: str = "",
    proof_blob_name: str = "",
) -> bool:
    """Attaches or replaces proof metadata on an active transaction strictly scoped to workspace_id."""
    if not tx_id or not workspace_id or not str(workspace_id).strip():
        return False
    ws_id = str(workspace_id).strip()
    default_ws = get_default_workspace_id()
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            ws_clause = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
            cursor.execute(
                f"SELECT id FROM transactions WHERE id = ? AND deleted_at IS NULL AND {ws_clause}",
                (int(tx_id), ws_id),
            )
            if not cursor.fetchone():
                return False
            cursor.execute(
                f"""
                UPDATE transactions
                SET proof_image_path = ?,
                    original_image_path = ?,
                    proof_file_id = ?,
                    proof_blob_name = ?,
                    proof_uploaded_at = ?,
                    updated_at = ?
                WHERE id = ? AND deleted_at IS NULL AND {ws_clause}
                """,
                (
                    str(proof_image_path or ""),
                    str(proof_image_path or ""),
                    str(proof_file_id or ""),
                    str(proof_blob_name or ""),
                    now_utc,
                    now_utc,
                    int(tx_id),
                    ws_id,
                ),
            )
            updated = cursor.rowcount > 0
            if updated:
                increment_revision_and_mark_dirty(conn)
            conn.commit()
            return updated


def update_transaction_proof_blob(tx_id: int, workspace_id: str, proof_blob_name: str) -> bool:
    """Stores the Azure Blob Storage object name for an existing transaction proof, strictly workspace-scoped."""
    if not tx_id or not workspace_id or not proof_blob_name:
        return False
    ws_id = str(workspace_id).strip()
    default_ws = get_default_workspace_id()
    now_utc = utc_now_iso()
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            ws_clause = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
            cursor.execute(
                f"""
                UPDATE transactions
                SET proof_blob_name = ?, updated_at = ?
                WHERE id = ? AND deleted_at IS NULL AND {ws_clause}
                """,
                (str(proof_blob_name), now_utc, int(tx_id), ws_id),
            )
            ok = cursor.rowcount > 0
            if ok:
                increment_revision_and_mark_dirty(conn)
            conn.commit()
            return ok


def record_payment_message(
    workspace_id: str,
    chat_id: int | str,
    message_id: int | str,
    transaction_id: int,
) -> None:
    """Records a bot-sent payment/detail message ID mapped to a transaction ID for reply-based proof attachment."""
    if not workspace_id or chat_id is None or message_id is None or not transaction_id:
        return
    try:
        with LEDGER_LOCK:
            with get_db_connection() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO payment_messages (workspace_id, chat_id, message_id, transaction_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(workspace_id).strip(), str(chat_id), str(message_id), int(transaction_id), utc_now_iso()),
                )
                conn.commit()
    except Exception as e:
        logger.debug(f"Notice recording payment message mapping: {e}")


def resolve_transaction_from_reply(
    chat_id: int | str,
    reply_message_id: int | str,
    workspace_id: str,
    reply_text: str = "",
) -> Optional[dict]:
    """
    Resolves a replied-to Telegram message to an active transaction in the given workspace.
    Checks:
      1. payment_messages mapping table (scoped to workspace_id).
      2. transactions.telegram_chat_id + telegram_message_id (scoped to workspace_id).
      3. Explicit payment ID pattern in bot message text (scoped via get_transaction_by_id).
    """
    if not workspace_id or not str(workspace_id).strip():
        return None
    ws_id = str(workspace_id).strip()
    default_ws = get_default_workspace_id()

    with get_db_connection() as conn:
        cursor = conn.cursor()
        # 1. Lookup in payment_messages
        if chat_id is not None and reply_message_id is not None:
            cursor.execute(
                """
                SELECT transaction_id FROM payment_messages
                WHERE chat_id = ? AND message_id = ? AND workspace_id = ?
                LIMIT 1
                """,
                (str(chat_id), str(reply_message_id), ws_id),
            )
            pm_row = cursor.fetchone()
            if pm_row:
                tx = get_transaction_by_id(int(pm_row["transaction_id"]), workspace_id=ws_id)
                if tx:
                    return tx

            # 2. Lookup by user's original message_id stored on transactions
            ws_clause = "(workspace_id = ? OR workspace_id IS NULL)" if ws_id == default_ws else "workspace_id = ?"
            cursor.execute(
                f"""
                SELECT * FROM transactions
                WHERE telegram_chat_id = ? AND telegram_message_id = ?
                  AND deleted_at IS NULL AND {ws_clause}
                ORDER BY id DESC LIMIT 1
                """,
                (str(chat_id), str(reply_message_id), ws_id),
            )
            tx_row = cursor.fetchone()
            if tx_row:
                return dict(tx_row)

    # 3. Parse explicit transaction ID from bot payment card text
    if reply_text:
        import re as _re
        patterns = (
            r"(?:Payment Saved!|Transaction Details|Already Saved!|Editing Transaction|Delete Transaction|Cafeteria Order Tagged!)\s*#(\d+)",
            r"ID:\s*#(\d+)",
            r"Transaction\s*#(\d+)\s*Updated",
            r"Payment\s*#(\d+)",
        )
        for pat in patterns:
            m = _re.search(pat, reply_text, _re.IGNORECASE)
            if m:
                tx = get_transaction_by_id(int(m.group(1)), workspace_id=ws_id)
                if tx:
                    return tx

    return None


def save_pending_proof_upload(
    token: str,
    workspace_id: str,
    user_id: int,
    chat_id: int | str,
    file_path: str,
    file_id: str = "",
    target_tx_id: Optional[int] = None,
    action_kind: str = "unmatched",
) -> None:
    """Persists a staged proof image upload awaiting user selection or replacement confirmation."""
    if not token or not workspace_id:
        return
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO pending_proof_uploads (
                    token, workspace_id, user_id, chat_id, target_tx_id, file_path, file_id, action_kind, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(token),
                    str(workspace_id).strip(),
                    int(user_id or 0),
                    str(chat_id),
                    int(target_tx_id) if target_tx_id is not None else None,
                    str(file_path),
                    str(file_id or ""),
                    str(action_kind or "unmatched"),
                    utc_now_iso(),
                ),
            )
            conn.commit()


def get_pending_proof_upload(token: str, workspace_id: str) -> Optional[dict]:
    """Fetches a staged proof upload strictly scoped to workspace_id."""
    if not token or not workspace_id:
        return None
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM pending_proof_uploads WHERE token = ? AND workspace_id = ?",
            (str(token), str(workspace_id).strip()),
        )
        row = cursor.fetchone()
        return dict(row) if row else None


def delete_pending_proof_upload(token: str, workspace_id: str) -> None:
    """Deletes a staged proof upload entry strictly scoped to workspace_id."""
    if not token or not workspace_id:
        return
    with LEDGER_LOCK:
        with get_db_connection() as conn:
            conn.execute(
                "DELETE FROM pending_proof_uploads WHERE token = ? AND workspace_id = ?",
                (str(token), str(workspace_id).strip()),
            )
            conn.commit()


def get_transactions_with_local_proofs() -> list[dict]:
    """Returns all active transactions that have a local proof_image_path."""
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, uid, workspace_id, proof_image_path, proof_file_id, proof_blob_name
            FROM transactions
            WHERE deleted_at IS NULL
              AND proof_image_path IS NOT NULL
              AND proof_image_path != ''
            ORDER BY id ASC
            """
        )
        return [dict(r) for r in cursor.fetchall()]





