"""
Central Authorization and Access Control Module.
Enforces multi-tenant workspace role-based access control (RBAC: owner, admin, member, viewer)
with backward compatibility for single-user deployments.
"""

from dataclasses import dataclass
from typing import Optional, Dict, Any
from datetime import datetime
import html
from telegram import Update
from telegram.ext import ContextTypes
import config
from config import logger, is_restricted_user
from database.models import Workspace, WorkspaceMember

# Role Hierarchy: Higher integer = higher permission level
WORKSPACE_ROLE_HIERARCHY: Dict[str, int] = {
    'owner': 4,
    'admin': 3,
    'member': 2,
    'viewer': 1
}

# Command Policies: Explicit mapping of every bot command to its access policy
READ_ONLY_COMMANDS = {
    "start", "balance", "today", "history", "last5", "recent", "details", "ids",
    "date", "search", "find", "amount", "amt", "monthly", "stats", "filter",
    "sort", "chatid", "help", "menu", "cafeteria", "canteen", "cafestats",
    "cafespends", "budget", "digest", "status", "proof", "viewproof"
}

ADMIN_COMMANDS = {
    "edit", "delete", "setbalance",
    "restore", "importbackup", "backup", "backupnow", "undo", "revert", "setbudget", "addmenu", "delmenu",
    "cafeedit", "editcafe", "dashboard", "setmodel", "model",
    "gemini", "geministatus", "quota", "ai", "insights", "settings", "config"
}

# Command to Minimum Role Level Policy
COMMAND_ROLE_POLICY = {
    # Viewer & above (Read-Only)
    "start": "viewer", "balance": "viewer", "today": "viewer", "history": "viewer",
    "last5": "viewer", "recent": "viewer", "details": "viewer", "ids": "viewer",
    "date": "viewer", "search": "viewer", "find": "viewer", "amount": "viewer",
    "amt": "viewer", "monthly": "viewer", "stats": "viewer", "filter": "viewer",
    "sort": "viewer", "chatid": "viewer", "help": "viewer", "menu": "viewer",
    "cafeteria": "viewer", "canteen": "viewer", "cafestats": "viewer",
    "cafespends": "viewer", "budget": "viewer", "digest": "viewer",
    "status": "viewer", "members": "viewer", "workspace": "viewer", "workspaces": "viewer",
    "join": "viewer", "proof": "viewer", "viewproof": "viewer",

    # Member & above (Mutation: Logging Payments, Self-Edit/Delete, Self-Undo, Self-Export)
    "quick_add": "member", "attach": "member", "attachproof": "member",
    "edit": "member", "delete": "member", "undo": "member", "revert": "member",
    "dashboard": "member", "export": "member", "report": "member", "statement": "member",

    # Admin & above (Management & Mutations, AI Quota, Reports & Exports)
    "addmember": "admin", "add_member": "admin",
    "setbudget": "admin", "addmenu": "admin",
    "delmenu": "admin", "cafeedit": "admin", "editcafe": "admin",
    "backup": "admin", "backupnow": "admin",
    "invite": "admin", "invite_member": "admin", "audit": "admin",
    "setmodel": "admin", "model": "admin",
    "gemini": "admin", "geministatus": "admin", "quota": "admin", "ai": "admin", "insights": "admin",

    # Owner only (Governance, Initial Balance, Permissions & Disaster Recovery)
    "admin": "owner", "makeadmin": "owner", "promote": "owner",
    "demote": "owner", "removeadmin": "owner", "unadmin": "owner", "removemember": "owner",
    "setbalance": "owner", "restore": "owner", "importbackup": "owner",
    "setrole": "owner", "permissions": "owner", "roles": "owner",
    "settings": "owner", "config": "owner"
}

# Fine-grained Callback Role Policy — SINGLE SOURCE OF TRUTH (B10 / P1-N3)
CALLBACK_ROLE_POLICY = {
    # Viewer & above (Read-Only)
    "nav": "viewer", "filter": "viewer", "sort": "viewer",
    "cafe_stats": "viewer", "cafe_view_menu": "viewer", "tx_view": "viewer",
    "tx_proof": "viewer",
    "ws_switch": "viewer", "ws_reset": "viewer", "ws_reset_menu": "viewer", "menu_main": "viewer",

    # Member & above
    "ws_new_prompt": "member",
    "attach_tx": "member", "attach_tx_cancel": "member", "attach_p": "member",
    "proof_replace": "member", "proof_keep": "member",
    "proof_pick_list": "member", "proof_attach_sel": "member",
    "proof_scan_new": "member", "proof_discard": "member",
    "save_p": "member", "force_save_p": "member", "edit_p": "member",
    "ep_field": "member", "ep_back": "member", "cat_p": "member",
    "set_pcat": "member", "cancel_p": "member", "quick_add": "member",
    "undo_tx": "member", "undo_action": "member", "undo_confirm": "member",
    "undo_cancel": "member", "dup_tx": "member", "qa_payee": "member",
    "confirm_tx": "member", "cancel_tx": "member", "cafe_pick": "member",
    "cafe_mode": "member", "cafe_custom_prompt": "member", "cafe_cart_add": "member",
    "cafe_cart_clear": "member", "cafe_cart_done": "member", "cafe_cat": "member",
    "cafe_back": "member", "cafe_addon": "member", "cafe_edit_last": "member",
    "cafe_skip": "member",

    # Member & above (self-service edit/delete with ownership check)
    "select_edit": "member", "select_edit_cancel": "member",
    "select_delete": "member", "select_delete_cancel": "member",
    "edit_field": "member", "edit_cancel": "member",
    "delete_confirm": "member", "delete_cancel": "member", "correct_amount": "member",
    "edit_tx": "member", "delete_tx": "member", "export_file": "member",

    # Admin & above
    "cafe_edit": "admin", "cafe_menu_add_prompt": "admin", "cafe_menu_del_prompt": "admin",
    "cafe_del_item": "admin", "cafe_del_cancel": "admin", "backup_now": "admin",
    "rec_paid": "admin", "rec_skip": "admin", "rec_pause": "admin",
    "rec_resume": "admin", "rec_del": "admin", "close_month": "admin", "set_model": "admin",
    "refresh_gemini": "admin",
    "perm_remove": "admin", "perm_remove_confirm": "admin",

    # Owner only
    "auth_grant": "owner", "auth_deny": "owner", "perm_set": "owner",
    "perm_view": "owner", "perm_list": "owner",
    "restore_confirm": "owner", "restore_cancel": "owner",
    "json_import_confirm": "owner", "json_import_cancel": "owner",
    "settings_menu": "owner", "perm_matrix_menu": "owner", "perm_mat_view": "owner",
    "perm_mat_toggle": "owner", "perm_mat_reset": "owner", "perm_mat_reset_all": "owner",
    "set_def_role": "owner", "set_quick_confirm": "owner",
    "set_access_users": "owner", "set_access_remove": "owner", "set_access_add_prompt": "owner",
    "set_cap_tx": "owner", "set_cap_tx_val": "owner", "set_cap_month": "owner",
    "set_cap_month_val": "owner", "set_gemini_quota": "owner", "set_gemini_quota_val": "owner"
}

WORKSPACE_CALLBACK_POLICY = CALLBACK_ROLE_POLICY

# Derived views for test backwards compatibility
ADMIN_CALLBACK_ACTIONS = {k for k, v in CALLBACK_ROLE_POLICY.items() if v in ('admin', 'owner')}
READ_ONLY_CALLBACK_ACTIONS = {k for k, v in CALLBACK_ROLE_POLICY.items() if v == 'viewer'}


@dataclass
class RequestContext:
    """Carries resolved tenant workspace and membership identity for an incoming Telegram interaction."""
    workspace_id: str = ""
    chat_id: int = 0
    chat_type: str = "private"
    user_id: int = 0
    username: str = ""
    display_name: str = ""
    role: str = "member"  # 'owner', 'admin', 'member', 'viewer'
    workspace: Optional[Any] = None
    member: Optional[Any] = None
    telegram_user_id: Optional[int] = None

    def __post_init__(self):
        if self.telegram_user_id is not None and not self.user_id:
            self.user_id = int(self.telegram_user_id)
        elif self.user_id and self.telegram_user_id is None:
            self.telegram_user_id = int(self.user_id)

    def has_role(self, required_role: str) -> bool:
        """Evaluates whether caller meets or exceeds the required role level."""
        caller_level = WORKSPACE_ROLE_HIERARCHY.get(self.role, 0)
        req_level = WORKSPACE_ROLE_HIERARCHY.get(required_role, 2)
        return caller_level >= req_level


def get_effective_user_id(update: Update) -> Optional[int]:
    """Extracts integer user_id from update if present."""
    if not update:
        return None
    user = update.effective_user
    if not user:
        return None
    try:
        return int(user.id)
    except (ValueError, TypeError):
        return None


def get_effective_chat_id(update: Update) -> Optional[int]:
    """Extracts integer chat_id from update if present."""
    if not update:
        return None
    chat = update.effective_chat
    if not chat:
        return None
    try:
        return int(chat.id)
    except (ValueError, TypeError):
        return None


def is_super_admin(user_id: Optional[int]) -> bool:
    """Returns True if user_id is in configured emergency SUPER_ADMIN_USER_IDS."""
    if user_id is None:
        return False
    super_admins = getattr(config, 'SUPER_ADMIN_USER_IDS', [])
    try:
        return int(user_id) in super_admins
    except (ValueError, TypeError):
        return False


def is_global_owner(user_id: Any) -> bool:
    """True only for the configured bot owner, in any chat."""
    if user_id is None:
        return False
    uid = str(user_id).strip()
    owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
    if owner_id is not None and uid == str(owner_id).strip():
        return True
    extra = getattr(config, "SUPER_ADMIN_IDS", None) or getattr(config, "SUPER_ADMIN_USER_IDS", None) or []
    return uid in {str(x).strip() for x in extra}


def is_owner(update: Update, workspace_id: Optional[str] = None) -> bool:
    """
    Returns True if caller is emergency SUPER_ADMIN, global bot owner,
    or owner of the workspace in workspace_members.
    """
    user_id = get_effective_user_id(update)
    if user_id is None:
        return False
    if is_global_owner(user_id):
        return True
    if is_super_admin(user_id):
        return True

    from database.queries import get_workspace_member, get_workspace_by_chat_id, get_default_workspace_id
    chat_id = get_effective_chat_id(update)
    chat = getattr(update, 'effective_chat', None)
    chat_type = getattr(chat, 'type', 'private') if chat else 'private'
    ws_id = workspace_id or (get_user_active_workspace(user_id) if chat_type == 'private' else None)
    if not ws_id and chat_id is not None:
        ws = get_workspace_by_chat_id(chat_id)
        if ws:
            ws_id = ws.id
        else:
            ws_id = get_default_workspace_id()
    # Restricted users are strictly member only, never owner in this workspace
    if is_restricted_user(user_id, workspace_id=ws_id):
        return False
    if ws_id:
        member = get_workspace_member(ws_id, user_id)
        if member and member.role == 'owner' and member.is_active and getattr(member, 'status', 'active') == 'active':
            return True
    return False


def is_admin_or_owner(update: Update, workspace_id: Optional[str] = None) -> bool:
    """Returns True if caller is emergency super admin, global bot owner, workspace owner, or workspace admin."""
    user_id = get_effective_user_id(update)
    if user_id is None:
        return False
    if is_super_admin(user_id):
        return True
    if is_owner(update, workspace_id=workspace_id):
        return True
    from database.queries import get_workspace_by_chat_id, get_workspace_member, get_default_workspace_id
    chat_id = get_effective_chat_id(update)
    chat = getattr(update, 'effective_chat', None)
    chat_type = getattr(chat, 'type', 'private') if chat else 'private'
    ws_id = workspace_id or (get_user_active_workspace(user_id) if chat_type == 'private' else None)
    if not ws_id and chat_id is not None:
        ws = get_workspace_by_chat_id(chat_id)
        if ws:
            ws_id = ws.id
        else:
            ws_id = get_default_workspace_id()
    if ws_id:
        member = get_workspace_member(ws_id, user_id)
        if member and member.role in ('admin', 'owner') and member.is_active and getattr(member, 'status', 'active') == 'active':
            return True
    return False

is_admin = is_admin_or_owner


def is_editor(update: Update, workspace_id: Optional[str] = None) -> bool:
    """Returns True if caller is emergency super admin, global bot owner, workspace owner, admin, or active member."""
    user_id = get_effective_user_id(update)
    if user_id is None:
        return False
    if is_super_admin(user_id):
        return True
    if is_owner(update, workspace_id=workspace_id):
        return True
    from database.queries import get_workspace_by_chat_id, get_workspace_member, get_default_workspace_id
    chat_id = get_effective_chat_id(update)
    chat = getattr(update, 'effective_chat', None)
    chat_type = getattr(chat, 'type', 'private') if chat else 'private'
    ws_id = workspace_id or (get_user_active_workspace(user_id) if chat_type == 'private' else None)
    if not ws_id and chat_id is not None:
        ws = get_workspace_by_chat_id(chat_id)
        if ws:
            ws_id = ws.id
        else:
            ws_id = get_default_workspace_id()
    if ws_id:
        member = get_workspace_member(ws_id, user_id)
        if member and member.role in ('admin', 'owner', 'member') and member.is_active and getattr(member, 'status', 'active') == 'active':
            return True
    return False

is_member = is_editor


def is_viewer(update: Update, workspace_id: Optional[str] = None) -> bool:
    """Returns True if caller is emergency super admin, global bot owner, workspace owner, admin, member, or viewer."""
    user_id = get_effective_user_id(update)
    if user_id is None:
        return False
    if is_super_admin(user_id):
        return True
    return is_authorized_user(update, workspace_id=workspace_id)


def is_authorized_user(update: Update, workspace_id: Optional[str] = None) -> bool:
    """
    Returns True if caller has active membership in the target/current workspace,
    or is emergency SUPER_ADMIN. Group membership or chat_id alone does not grant access.

    P2-ax Architecture Note:
    Telegram command permissions are evaluated in real-time against SQLite
    (workspace_members, access_requests) rather than relying on in-memory role caches.
    This guarantees that permission revocations, role promotions, or workspace switches
    take effect immediately on the very next Telegram command.
    In contrast, Web Dashboard sessions use short-lived cached session tokens (30m)
    backed by `dashboard_sessions` in `services/dashboard_auth.py`.
    """
    user_id = get_effective_user_id(update)
    chat_id = get_effective_chat_id(update)
    if user_id is None or chat_id is None:
        return False

    if is_super_admin(user_id):
        return True

    from database.queries import get_workspace_by_chat_id, get_workspace_member, get_workspace_member_record, get_default_workspace_id
    from database.db import get_db_connection
    chat = getattr(update, 'effective_chat', None)
    chat_type = getattr(chat, 'type', 'private') if chat else 'private'
    ws_id = workspace_id or (get_user_active_workspace(user_id) if chat_type == 'private' else None)
    if not ws_id and chat_type == 'private':
        def_id = get_default_workspace_id()
        if def_id:
            def_rec = get_workspace_member_record(def_id, user_id)
            if def_rec and def_rec.is_active and getattr(def_rec, 'status', 'active') == 'active':
                ws_id = def_id
    if not ws_id:
        ws = get_workspace_by_chat_id(chat_id)
        if ws:
            ws_id = ws.id
    if not ws_id and chat_type == 'private':
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT wm.workspace_id 
                FROM workspace_members wm 
                JOIN workspaces w ON wm.workspace_id = w.id 
                WHERE wm.telegram_user_id = ? AND wm.is_active = 1 
                  AND w.is_active = 1 AND (wm.status IS NULL OR wm.status = 'active')
                ORDER BY wm.joined_at ASC LIMIT 1
            """, (user_id,))
            m_row = cursor.fetchone()
            if m_row:
                ws_id = m_row['workspace_id']

    # If the user has an explicit deactivated/revoked record in this workspace, denial is absolute
    if ws_id:
        rec = get_workspace_member_record(ws_id, user_id)
        if rec and (not rec.is_active or getattr(rec, 'status', 'active') in ('suspended', 'removed', 'revoked')):
            return False

    if is_owner(update, workspace_id=workspace_id):
        return True

    if getattr(config, 'LEGACY_SINGLE_TENANT_MODE', False) or getattr(config, 'WORKSPACE_MIGRATION_COMPATIBILITY', False):
        group_id = getattr(config, 'TELEGRAM_GROUP_ID', None)
        if group_id is not None:
            try:
                if chat_id == int(group_id):
                    return True
            except (ValueError, TypeError):
                pass

    if ws_id:
        member = get_workspace_member(ws_id, user_id)
        if member and member.is_active and getattr(member, 'status', 'active') == 'active':
            return True

    return False



_USER_ACTIVE_WORKSPACES: Dict[int, str] = {}

def clear_user_active_workspace_cache(user_id: Optional[int] = None) -> None:
    """Clears the in-memory active workspace cache for a user or globally."""
    if user_id is None:
        _USER_ACTIVE_WORKSPACES.clear()
    else:
        _USER_ACTIVE_WORKSPACES.pop(int(user_id), None)

def get_user_active_workspace(user_id: int) -> Optional[str]:
    """Retrieves the active workspace ID override for a user in private DM using stable settings namespace."""
    if not user_id:
        return None
    from database.queries import get_workspace_by_id
    from database.db import get_db_connection
    ws_id = _USER_ACTIVE_WORKSPACES.get(user_id)
    if ws_id:
        # Verify cached workspace still exists in DB
        if get_workspace_by_id(str(ws_id)):
            return ws_id
        _USER_ACTIVE_WORKSPACES.pop(user_id, None)

    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM settings WHERE key = ?", (f"user_active_ws:{user_id}",))
            row = cursor.fetchone()
            val = str(row['value']) if row and row['value'] else None
            if not val:
                # Fallback to check workspace_settings under any workspace (backward compatibility)
                cursor.execute("SELECT value FROM workspace_settings WHERE key = ? ORDER BY updated_at DESC LIMIT 1", (f"user_active_ws:{user_id}",))
                w_row = cursor.fetchone()
                val = str(w_row['value']) if w_row and w_row['value'] else None
        if val:
            if get_workspace_by_id(str(val)):
                _USER_ACTIVE_WORKSPACES[user_id] = str(val)
                return str(val)
            else:
                # Stale or deleted workspace reference: clean up immediately
                _USER_ACTIVE_WORKSPACES.pop(user_id, None)
                set_user_active_workspace(user_id, None)
    except Exception:
        pass
    return None

def set_user_active_workspace(user_id: int, workspace_id: Optional[str]):
    """Sets or clears the active workspace ID override for a user in private DM under a stable namespace."""
    if not user_id:
        return
    try:
        from database.db import get_db_connection, LEDGER_LOCK
        from database.queries import utc_now_iso, get_default_workspace_id
        now_utc = utc_now_iso()
        key = f"user_active_ws:{user_id}"
        def_id = get_default_workspace_id()
        with LEDGER_LOCK:
            with get_db_connection() as conn:
                cursor = conn.cursor()
                if workspace_id:
                    _USER_ACTIVE_WORKSPACES[user_id] = str(workspace_id)
                    cursor.execute(
                        "INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                        (key, str(workspace_id), now_utc)
                    )
                    cursor.execute(
                        "INSERT OR REPLACE INTO workspace_settings (workspace_id, key, value, updated_at) VALUES (?, ?, ?, ?)",
                        (def_id, key, str(workspace_id), now_utc)
                    )
                else:
                    _USER_ACTIVE_WORKSPACES.pop(user_id, None)
                    cursor.execute("DELETE FROM settings WHERE key = ?", (key,))
                    cursor.execute("DELETE FROM workspace_settings WHERE key = ?", (key,))
                conn.commit()
    except Exception as e:
        logger.error(f"Failed to set user active workspace: {e}")


def get_workspace_context(update: Update) -> Optional[RequestContext]:
    """
    Extracts and resolves workspace context and membership for an Update synchronously.
    Handles auto-provisioning for private chats and group chats.
    """
    if not update:
        return None
    user_id = get_effective_user_id(update)
    chat_id = get_effective_chat_id(update)
    if user_id is None or chat_id is None:
        return None

    chat = update.effective_chat
    user = update.effective_user
    raw_type = getattr(chat, 'type', 'private')
    chat_type = str(raw_type) if isinstance(raw_type, str) else 'private'
    raw_title = getattr(chat, 'title', None) or getattr(chat, 'first_name', None) or "Workspace"
    chat_title = str(raw_title) if isinstance(raw_title, str) else "Workspace"
    raw_uname = getattr(user, 'username', '')
    username = str(raw_uname) if isinstance(raw_uname, str) else ''
    raw_name = getattr(user, 'full_name', None) or getattr(user, 'first_name', None) or username or str(user_id)
    display_name = str(raw_name) if isinstance(raw_name, str) else str(user_id)

    from database.queries import (
        get_workspace_by_chat_id, get_or_create_workspace,
        get_workspace_member, get_workspace_member_record, add_workspace_member, get_all_workspace_members,
        get_workspace_setting, get_workspace_by_id, get_default_workspace_id
    )

    try:
        is_global_owner = False
        owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
        if owner_id is not None:
            try:
                is_global_owner = (int(user_id) == int(owner_id))
            except (ValueError, TypeError):
                pass

        # Check if user has switched active workspace (applies strictly to private DMs, never group chats)
        if chat_type == 'private':
            active_ws_id = get_user_active_workspace(user_id)
            if active_ws_id:
                switched_ws = get_workspace_by_id(active_ws_id)
                if switched_ws:
                    if not switched_ws.is_active or getattr(switched_ws, 'status', 'active') not in ('active',):
                        return None
                    member = get_workspace_member(switched_ws.id, user_id)
                    if is_super_admin(user_id) or is_global_owner:
                        caller_role = 'owner'
                    else:
                        if not member or not member.is_active or getattr(member, 'status', 'active') in ('suspended', 'removed'):
                            return None
                        caller_role = member.role
                    if is_restricted_user(user_id, workspace_id=switched_ws.id) and caller_role == 'owner':
                        caller_role = 'member'
                    return RequestContext(
                        workspace_id=switched_ws.id,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        user_id=user_id,
                        username=username,
                        display_name=display_name,
                        role=caller_role,
                        workspace=switched_ws,
                        member=member,
                        telegram_user_id=user_id
                    )

        ws = None
        # In private DMs: if caller has not switched workspaces, use the default workspace (e.g. Payment (Group))
        # strictly for the global bot owner. All other users (members, admins) use their private DM chat's own
        # workspace unless they have explicitly switched workspaces via /workspace.
        if chat_type == 'private':
            def_ws_id = get_default_workspace_id()
            if def_ws_id and is_global_owner:
                ws = get_workspace_by_id(def_ws_id)
            else:
                ws = get_workspace_by_chat_id(chat_id)
        else:
            ws = get_workspace_by_chat_id(chat_id)

        if ws is None:
            if not is_authorized_user(update):
                return None
            creator_id = user_id
            if getattr(config, 'LEGACY_SINGLE_TENANT_MODE', False) or is_global_owner:
                legacy_owner = getattr(config, 'TELEGRAM_USER_ID', None)
                if legacy_owner:
                    try:
                        creator_id = int(legacy_owner)
                    except (ValueError, TypeError):
                        pass
            ws = get_or_create_workspace(
                chat_id,
                chat_type=chat_type,
                title=chat_title,
                creator_user_id=creator_id,
                username=username,
                display_name=display_name
            )

        existing_record = get_workspace_member_record(ws.id, user_id)
        if existing_record is not None:
            if not existing_record.is_active or getattr(existing_record, 'status', 'active') in ('suspended', 'removed', 'revoked'):
                logger.info(f"User {user_id} is explicitly revoked/inactive in workspace {ws.id}. Context resolution denied.")
                return None
            member = existing_record
            caller_role = member.role
            if is_super_admin(user_id):
                caller_role = 'owner'
            elif getattr(config, 'LEGACY_SINGLE_TENANT_MODE', False) or is_global_owner:
                owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
                if owner_id is not None and user_id == int(owner_id):
                    caller_role = 'owner'
        else:
            member = None
            if get_workspace_setting(ws.id, f"removed_user:{user_id}") == '1':
                logger.info(f"User {user_id} was removed from workspace {ws.id}. Context resolution denied.")
                return None

            if is_super_admin(user_id):
                caller_role = 'owner'
            elif getattr(config, 'LEGACY_SINGLE_TENANT_MODE', False) or is_global_owner:
                owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
                if owner_id is not None and user_id == int(owner_id):
                    caller_role = 'owner'
                elif chat_type in ('group', 'supergroup'):
                    caller_role = 'viewer'
                else:
                    return None
            elif chat_type in ('group', 'supergroup'):
                default_role = get_workspace_setting(ws.id, 'default_member_role') or getattr(config, 'DEFAULT_MEMBER_ROLE', 'member')
                member = add_workspace_member(
                    ws.id, user_id,
                    username=username,
                    display_name=display_name,
                    role=default_role,
                    is_auto_add=True
                )
                if not member:
                    logger.info(f"User {user_id} could not be added to workspace {ws.id}. Context resolution denied.")
                    return None
                caller_role = member.role if member else default_role
            elif chat_type == 'private':
                role = 'member' if is_restricted_user(user_id, workspace_id=ws.id) else 'owner'
                member = add_workspace_member(
                    ws.id, user_id,
                    username=username,
                    display_name=display_name,
                    role=role
                )
                caller_role = role
            else:
                return None

        if is_restricted_user(user_id, workspace_id=ws.id) and caller_role == 'owner':
            caller_role = 'member'


        return RequestContext(
            workspace_id=ws.id,
            chat_id=chat_id,
            chat_type=chat_type,
            user_id=user_id,
            username=username,
            display_name=display_name,
            role=caller_role,
            workspace=ws,
            member=member
        )
    except Exception as e:
        logger.error(f"Error resolving workspace context for user={user_id}, chat={chat_id}: {e}")
        return None


def get_effective_view_user_id(ctx: Optional[RequestContext], caller_id: Optional[int]) -> Optional[int]:
    """
    Determines whether queries should be scoped to a single user or view the whole workspace ledger.
    - Owner and Admin always see the full workspace ledger (view_user_id = None).
    - If the workspace is a group workspace (workspace.chat_type in ('group', 'supergroup')),
      all roles (Owner, Admin, Member, Viewer) see the full group transactions (view_user_id = None).
    - In a personal DM workspace:
      Owner and Admin see full ledger (None).
      Member and Viewer see only their own transactions (caller_id).
    """
    if not ctx:
        return caller_id
    role = (getattr(ctx, 'role', 'member') or 'member').lower()
    if role in ('owner', 'admin'):
        return None

    ws_obj = getattr(ctx, 'workspace', None)
    ws_chat_type = (getattr(ws_obj, 'chat_type', None) or getattr(ctx, 'chat_type', 'private') or 'private').lower()
    if ws_chat_type in ('group', 'supergroup'):
        return None

    return caller_id


async def resolve_workspace_context(
    update: Update,
    required_policy: Optional[str] = None
) -> Optional[RequestContext]:
    """
    Asynchronously resolves workspace context and enforces role policy.
    If unauthorized or role is insufficient, replies with a user-friendly notice and returns None.
    """
    if not is_authorized_user(update):
        user_id = get_effective_user_id(update)
        chat_id = get_effective_chat_id(update)
        logger.warning(f"Unauthorized access rejected for user={user_id}, chat={chat_id}")
        if update.callback_query:
            try:
                await update.callback_query.answer("❌ Unauthorized access.", show_alert=True)
            except Exception:
                pass
        elif update.effective_message:
            try:
                await update.effective_message.reply_text("❌ Unauthorized user.")
            except Exception:
                pass
        return None

    ctx = get_workspace_context(update)
    if not ctx:
        if update.callback_query:
            try:
                await update.callback_query.answer("⛔ Access denied.", show_alert=True)
            except Exception:
                pass
        return None

    if required_policy is not None:
        target_role = COMMAND_ROLE_POLICY.get(required_policy, required_policy)
        if target_role == "read_only":
            target_role = "viewer"
        req_level = WORKSPACE_ROLE_HIERARCHY.get(target_role, 1 if required_policy == "read_only" else 2)
        caller_level = WORKSPACE_ROLE_HIERARCHY.get(ctx.role, 0)
        if caller_level < req_level:
            from utils.telemetry import increment_metric
            increment_metric("auth_denials")
            logger.warning(
                f"Access denied for user={ctx.user_id} (role={ctx.role}) in workspace={ctx.workspace_id}: "
                f"requires {target_role} (level {req_level})"
            )
            refusal_text = (
                f"⛔ <b>Access Restricted:</b> This action requires "
                f"<code>{target_role.upper()}</code> role in this workspace.\n"
                f"<i>Your current role: <b>{ctx.role.title()}</b></i>"
            )
            msg_target = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
            if update.callback_query:
                try:
                    await update.callback_query.answer(
                        f"⛔ Restricted: Requires {target_role} role.",
                        show_alert=True
                    )
                except Exception:
                    pass
            elif msg_target:
                try:
                    await msg_target.reply_text(refusal_text, parse_mode='HTML')
                except Exception:
                    pass
            return None

    return ctx

# Alias for concise import
resolve_context = resolve_workspace_context


async def require_authorized(update: Update, context: Optional[ContextTypes.DEFAULT_TYPE] = None) -> bool:
    """
    Ensures the user or chat has basic read-only or workspace authorization.

    Evaluates authorization in multiple tiers:
    1. Authorized user/chat: returns True immediately.
    2. Unauthorized interaction:
       - Increments 'auth_denials' metric.
       - If access request is 'pending', notifies the user that approval is pending.
       - If access request is 'rejected' or user is deactivated, notifies access denied.
       - If first-time user, submits an access request and dispatches inline approval prompt to bot owner.

    Args:
        update: Incoming Telegram Update object containing user and message/callback details.
        context: Optional Telegram bot callback context.

    Returns:
        bool: True if authorized to proceed with command/interaction, False if denied.
    """
    if is_authorized_user(update):
        return True

    user_id = get_effective_user_id(update)
    chat_id = get_effective_chat_id(update)
    if not user_id or not chat_id:
        return False

    from database.queries import get_access_request, create_access_request, get_workspace_member, get_workspace_by_chat_id
    from utils.telemetry import increment_metric
    increment_metric("auth_denials")
    logger.warning(f"Unauthorized interaction from user={user_id}, chat={chat_id}")

    user = update.effective_user
    chat = update.effective_chat
    username = getattr(user, 'username', '') or ''
    full_name = getattr(user, 'full_name', '') or getattr(user, 'first_name', '') or username or str(user_id)
    chat_type = getattr(chat, 'type', 'private') or 'private'

    req = get_access_request(user_id)
    status = req.get('status') if req else None

    # Check if user has an explicit deactivated membership in this workspace
    ws = get_workspace_by_chat_id(chat_id)
    member = get_workspace_member(ws.id, user_id) if ws else None
    if member and not member.is_active:
        status = 'rejected'

    if update.callback_query:
        if status == 'rejected':
            try:
                await update.callback_query.answer("⛔ Access Denied. You do not have permission to use this bot.", show_alert=True)
            except Exception:
                pass
        else:
            try:
                await update.callback_query.answer("⏳ Access Request Pending. Awaiting approval from the bot owner.", show_alert=True)
            except Exception:
                pass
        return False

    msg_target = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
    if not msg_target:
        return False

    if status == 'rejected':
        try:
            await msg_target.reply_text(
                "⛔ <b>Access Denied</b>\n\n"
                "You do not have permission to access this bot. Please contact the administrator.",
                parse_mode='HTML'
            )
        except Exception:
            pass
        return False

    if status == 'pending':
        try:
            await msg_target.reply_text(
                "⏳ <b>Access Request Pending</b>\n\n"
                "Your request to access Payment Tracker has been submitted and is awaiting approval from the bot owner.\n\n"
                "<i>You will receive a notification here once approved.</i>",
                parse_mode='HTML'
            )
        except Exception:
            pass
        return False

    # New user: Create access request and notify bot owner
    create_access_request(
        telegram_user_id=user_id,
        username=username,
        display_name=full_name,
        chat_id=chat_id,
        chat_type=chat_type
    )

    try:
        await msg_target.reply_text(
            "⏳ <b>Access Request Submitted</b>\n\n"
            "Welcome! This bot requires owner approval to protect financial privacy.\n\n"
            "Your access request has been sent to the bot owner. You will receive a message here as soon as permission is granted.",
            parse_mode='HTML'
        )
    except Exception as e:
        logger.error(f"Failed to reply to new user {user_id}: {e}")

    # Notify Bot Owner with Interactive Inline Buttons
    owner_id = getattr(config, 'TELEGRAM_USER_ID', None)
    if owner_id:
        try:
            bot = getattr(context, 'bot', None) if context else None
            if not bot and hasattr(update, 'get_bot'):
                bot = update.get_bot()
            if bot:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup
                time_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                owner_msg = (
                    "🔔 <b>New User Access Request</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 <b>Name:</b> {html.escape(full_name)}\n"
                    f"💬 <b>Username:</b> @{html.escape(username) if username else 'N/A'}\n"
                    f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
                    f"💬 <b>Chat Type:</b> <code>{chat_type}</code>\n"
                    f"📅 <b>Time:</b> {time_str}\n\n"
                    "<i>Approving activates the requester's own personal ledger:</i>"
                )
                markup = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("✅ Approve", callback_data=f"auth_grant:{user_id}"),
                        InlineKeyboardButton("❌ Reject / Block", callback_data=f"auth_deny:{user_id}")
                    ]
                ])
                await bot.send_message(
                    chat_id=int(owner_id),
                    text=owner_msg,
                    reply_markup=markup,
                    parse_mode='HTML'
                )
        except Exception as e:
            logger.error(f"Failed to notify owner {owner_id} of access request: {e}", exc_info=True)

    return False


async def require_member(update: Update, silent: bool = False) -> bool:
    """
    Ensures the caller has at least 'member' role in the current workspace (member, admin, or owner).
    Viewers and strangers are rejected with a clear role requirement notice.
    """
    if is_owner(update) or is_admin_or_owner(update):
        return True

    chat_id = get_effective_chat_id(update)
    user_id = get_effective_user_id(update)
    if user_id is not None:
        from database.queries import get_workspace_by_chat_id, get_workspace_member, get_workspace_member_record, get_default_workspace_id
        chat = getattr(update, 'effective_chat', None)
        chat_type = getattr(chat, 'type', 'private') if chat else 'private'
        ws_id = get_user_active_workspace(user_id) if chat_type == 'private' else None
        if not ws_id and chat_type == 'private':
            def_id = get_default_workspace_id()
            if def_id:
                def_rec = get_workspace_member_record(def_id, user_id)
                if def_rec and def_rec.is_active and getattr(def_rec, 'status', 'active') == 'active':
                    ws_id = def_id
        if not ws_id and chat_id is not None:
            ws = get_workspace_by_chat_id(chat_id)
            if ws:
                ws_id = ws.id
        if ws_id:
            member = get_workspace_member(ws_id, user_id)
            if member and member.role in ('member', 'admin', 'owner') and member.is_active and getattr(member, 'status', 'active') == 'active':
                return True

    if silent:
        return False

    from utils.telemetry import increment_metric
    increment_metric("auth_denials")
    logger.warning(f"Payment action blocked for non-member user={user_id}, chat={chat_id}")

    refusal_text = "⛔ <b>Member Only:</b> Logging or managing payments is restricted to <code>MEMBER</code> or higher role in this workspace."
    msg_target = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
    if update.callback_query:
        try:
            await update.callback_query.answer("⛔ Access Restricted: Requires Member role.", show_alert=True)
        except Exception:
            pass
    elif msg_target:
        try:
            await msg_target.reply_text(refusal_text, parse_mode='HTML')
        except Exception:
            pass
    return False


async def require_admin(update: Update, silent: bool = False) -> bool:
    """
    Ensures the caller has administrative role in current workspace or is global bot owner.
    Non-admin members and strangers are rejected with a clear admin-only notice.
    """
    if is_owner(update) or is_admin_or_owner(update):
        return True

    chat_id = get_effective_chat_id(update)
    user_id = get_effective_user_id(update)
    if user_id is not None:
        from database.queries import get_workspace_by_chat_id, get_workspace_member, get_workspace_member_record, get_default_workspace_id
        chat = getattr(update, 'effective_chat', None)
        chat_type = getattr(chat, 'type', 'private') if chat else 'private'
        ws_id = get_user_active_workspace(user_id) if chat_type == 'private' else None
        if not ws_id and chat_type == 'private':
            def_id = get_default_workspace_id()
            if def_id:
                def_rec = get_workspace_member_record(def_id, user_id)
                if def_rec and def_rec.is_active and getattr(def_rec, 'status', 'active') == 'active':
                    ws_id = def_id
        if not ws_id and chat_id is not None:
            ws = get_workspace_by_chat_id(chat_id)
            if ws:
                ws_id = ws.id
        if ws_id:
            member = get_workspace_member(ws_id, user_id)
            if member and member.role in ('admin', 'owner') and member.is_active and getattr(member, 'status', 'active') == 'active':
                return True

    if silent:
        return False

    from utils.telemetry import increment_metric
    increment_metric("auth_denials")
    logger.warning(f"Admin-only action blocked for non-owner user={user_id}, chat={chat_id}")

    refusal_text = "⛔ <b>Admin Only:</b> This action (mutation/settings/export/dashboard) is restricted to administrators."
    msg_target = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
    if update.callback_query:
        try:
            await update.callback_query.answer("⛔ Admin Only: This action requires Administrator role.", show_alert=True)
        except Exception:
            pass
    elif msg_target:
        try:
            await msg_target.reply_text(refusal_text, parse_mode='HTML')
        except Exception:
            pass
    return False


async def require_owner(update: Update, silent: bool = False) -> bool:
    """
    Ensures the caller is the true global bot owner.
    """
    user_id = get_effective_user_id(update)
    if is_global_owner(user_id):
        return True
    chat_id = get_effective_chat_id(update)

    if silent:
        return False

    from utils.telemetry import increment_metric
    increment_metric("auth_denials")
    logger.warning(f"Owner-only action blocked for user={user_id}, chat={chat_id}")

    refusal_text = "⛔ <b>Owner Only:</b> Access restricted — this command is strictly reserved for the Bot Owner."
    msg_target = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
    if update.callback_query:
        try:
            await update.callback_query.answer("⛔ Owner Only: Access restricted — strictly reserved for Bot Owner.", show_alert=True)
        except Exception:
            pass
    elif msg_target:
        try:
            await msg_target.reply_text(refusal_text, parse_mode='HTML')
        except Exception:
            pass
    return False


def get_command_policy(command: str) -> Optional[str]:
    """Returns role policy directly from COMMAND_ROLE_POLICY as the single source of truth."""
    cmd = command.lower().lstrip('/').lstrip('\\')
    return COMMAND_ROLE_POLICY.get(cmd)


def get_callback_policy(action: str) -> Optional[str]:
    """Returns role policy directly from CALLBACK_ROLE_POLICY as the single source of truth."""
    return CALLBACK_ROLE_POLICY.get(action)
