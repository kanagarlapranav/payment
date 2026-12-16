import asyncio
import io
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import backup as backup_cli
import config
import restore as restore_cli
from bot.auth import _USER_ACTIVE_WORKSPACES
from bot.commands import attach_command, details_command, proof_command, render_backup_status_text
from bot.handlers import _dispatch_callback_query, handle_image, handle_text
from database.db import get_db_connection, setup_database
from database.models import Transaction
from database.queries import (
    add_workspace_member,
    get_or_create_workspace,
    get_transaction_by_id,
    get_transactions_paginated,
    insert_transaction_with_balance,
)
from services.gdrive_service import (
    backup_database_to_drive,
    is_gdrive_available,
    list_drive_backups,
    restore_database_from_drive,
    restore_proofs_from_drive,
)
from services.proof_service import finalize_proof_for_transaction, resolve_local_proof_path
from services.scheduler_service import daily_cloud_backup_job, parse_daily_backup_time, register_scheduler_jobs


# ==============================================================================
# Fake In-Memory Google Drive v3 Service (Zero Network Calls)
# ==============================================================================

class _FakeExec:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


class _FakeFilesResource:
    def __init__(self):
        self._seq = 0
        self.items: dict[str, dict] = {}
        self.permissions_shared_calls: list[dict] = []

    @staticmethod
    def _read_media_bytes(media_body) -> bytes:
        if media_body is None:
            return b""
        if hasattr(media_body, "size") and hasattr(media_body, "getbytes"):
            sz = media_body.size()
            return media_body.getbytes(0, sz) if sz else b""
        fname = getattr(media_body, "_filename", None)
        if fname:
            return Path(fname).read_bytes()
        return b""

    def list(self, q: str = "", pageSize: int = 100, pageToken: str | None = None, **kwargs):
        def _run():
            matched = list(self.items.values())

            m_name = re.search(r"name = '((?:\\'|[^'])*)'", q)
            if m_name:
                target_name = m_name.group(1).replace("\\'", "'")
                matched = [f for f in matched if f["name"] == target_name]

            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                matched = [f for f in matched if f["mimeType"] == "application/vnd.google-apps.folder"]
            elif "mimeType != 'application/vnd.google-apps.folder'" in q:
                matched = [f for f in matched if f["mimeType"] != "application/vnd.google-apps.folder"]

            m_parent = re.search(r"'([^']+)' in parents", q)
            if m_parent:
                pid = m_parent.group(1)
                matched = [f for f in matched if pid in f.get("parents", [])]

            if "trashed = false" in q:
                matched = [f for f in matched if not f.get("trashed", False)]

            files_out = [
                {
                    "id": f["id"],
                    "name": f["name"],
                    "mimeType": f["mimeType"],
                    "size": str(len(f.get("data", b""))),
                    "createdTime": f["createdTime"],
                    "modifiedTime": f["modifiedTime"],
                }
                for f in matched
            ]
            return {"files": files_out}

        return _FakeExec(_run)

    def create(self, body: dict, media_body=None, **kwargs):
        def _run():
            self._seq += 1
            fid = f"gd_{self._seq}"
            now_iso = datetime.now(timezone.utc).isoformat()
            raw = self._read_media_bytes(media_body)
            parents = list(body.get("parents") or ["root"])
            item = {
                "id": fid,
                "name": body["name"],
                "mimeType": body.get("mimeType", "application/octet-stream"),
                "parents": parents,
                "data": raw,
                "trashed": False,
                "createdTime": now_iso,
                "modifiedTime": now_iso,
            }
            self.items[fid] = item
            return {"id": fid, "name": item["name"], "webViewLink": f"https://drive.google.com/file/d/{fid}"}

        return _FakeExec(_run)

    def update(self, fileId: str, media_body=None, **kwargs):
        def _run():
            item = self.items[fileId]
            if media_body is not None:
                item["data"] = self._read_media_bytes(media_body)
            item["modifiedTime"] = datetime.now(timezone.utc).isoformat()
            return {"id": fileId, "name": item["name"]}

        return _FakeExec(_run)

    def get_media(self, fileId: str, **kwargs):
        def _run():
            return self.items[fileId]["data"]

        return _FakeExec(_run)

    def delete(self, fileId: str, **kwargs):
        def _run():
            self.items.pop(fileId, None)
            return {}

        return _FakeExec(_run)


class FakeDriveService:
    def __init__(self):
        self._files = _FakeFilesResource()
        self._perms = MagicMock()

    def files(self):
        return self._files

    def permissions(self):
        return self._perms

    def find_folder(self, name: str, parent_id: str = "root") -> dict | None:
        for item in self._files.items.values():
            if (
                item["mimeType"] == "application/vnd.google-apps.folder"
                and item["name"] == name
                and parent_id in item["parents"]
            ):
                return item
        return None

    def list_files_in_folder(self, folder_id: str) -> list[dict]:
        return [
            item
            for item in self._files.items.values()
            if item["mimeType"] != "application/vnd.google-apps.folder" and folder_id in item["parents"]
        ]


class FailingDriveService:
    def files(self):
        raise RuntimeError("Simulated Google Drive outage")


def _make_jpeg_bytes(color: tuple[int, int, int] = (30, 140, 210), size: tuple[int, int] = (120, 160)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_tg_update(
    *,
    user_id: int,
    chat_id: int,
    text: str | None = None,
    photo_file_id: str | None = None,
    message_id: int = 2001,
    reply_to_message=None,
):
    update = MagicMock()
    user = SimpleNamespace(
        id=user_id,
        username=f"user_{user_id}",
        first_name=f"User{user_id}",
        full_name=f"User {user_id}",
        is_bot=False,
    )
    chat = SimpleNamespace(id=chat_id, type="private", title="Test Ledger")
    msg = MagicMock()
    msg.chat = chat
    msg.chat_id = chat_id
    msg.from_user = user
    msg.message_id = message_id
    msg.text = text
    msg.caption = ""
    msg.reply_to_message = reply_to_message
    msg.document = None
    status_stub = MagicMock()
    status_stub.message_id = message_id + 500
    status_stub.chat_id = chat_id
    status_stub.edit_text = AsyncMock()
    status_stub.delete = AsyncMock()
    msg.reply_text = AsyncMock(return_value=status_stub)
    msg.photo = [SimpleNamespace(file_id=photo_file_id, file_size=4096)] if photo_file_id else []

    update.effective_user = user
    update.effective_chat = chat
    update.effective_message = msg
    update.message = msg
    update.callback_query = None
    return update


def _make_cb_update(*, user_id: int, chat_id: int, data: str, message_id: int = 3001):
    update = MagicMock()
    user = SimpleNamespace(
        id=user_id,
        username=f"user_{user_id}",
        first_name=f"User{user_id}",
        full_name=f"User {user_id}",
        is_bot=False,
    )
    chat = SimpleNamespace(id=chat_id, type="private", title="Test Ledger")
    cb_msg = MagicMock()
    cb_msg.chat = chat
    cb_msg.chat_id = chat_id
    cb_msg.message_id = message_id
    cb_msg.text = ""
    cb_msg.caption = ""
    cb_msg.edit_text = AsyncMock()
    cb_msg.reply_text = AsyncMock()

    query = MagicMock()
    query.data = data
    query.from_user = user
    query.message = cb_msg
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()

    update.effective_user = user
    update.effective_chat = chat
    update.effective_message = cb_msg
    update.message = None
    update.callback_query = query
    return update


@pytest.fixture(autouse=True)
def isolated_gdrive_env(tmp_path, monkeypatch):
    proof_dir = tmp_path / "proofs"
    img_dir = tmp_path / "images"
    proof_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "PROOF_DIR", proof_dir)
    monkeypatch.setattr(config, "IMAGE_DIR", img_dir)
    monkeypatch.setattr(config, "AZURE_STORAGE_CONNECTION_STRING", "")
    monkeypatch.setattr(config, "GDRIVE_FOLDER_ID", "")
    monkeypatch.setattr(config, "GDRIVE_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setattr(config, "GDRIVE_CLIENT_ID", "")
    monkeypatch.setattr(config, "GDRIVE_CLIENT_SECRET", "")
    monkeypatch.setattr(config, "GDRIVE_REFRESH_TOKEN", "")
    _USER_ACTIVE_WORKSPACES.clear()

    with get_db_connection() as conn:
        for tbl in ("transactions", "payment_messages", "pending_proof_uploads", "pending_receipts", "undo_log", "workspace_members", "workspaces"):
            conn.execute(f"DELETE FROM {tbl}")
        conn.execute("DELETE FROM settings WHERE key LIKE 'user_active_ws:%' OR key IN ('last_gdrive_backup_at', 'last_drive_backup_at', 'last_azure_backup_at')")
        conn.commit()
    setup_database()
    yield


# ==============================================================================
# 1. Google Drive DB Snapshot, Proof Sync, Retention (14), Restore Tests
# ==============================================================================


def test_gdrive_daily_backup_uploads_db_and_proofs_privately(tmp_path):
    """
    Verification #4:
    - Manual/daily Drive backup creates SQLite snapshot `payment-YYYY-MM-DD-HHMM.db`
      via Online Backup API (`PRAGMA quick_check`).
    - Uploads into private `PaymentTrackerBackup/database/` and proofs into
      `PaymentTrackerBackup/proofs/<ws_slug>/`.
    - Never creates public sharing permissions.
    """
    ws = get_or_create_workspace(chat_id=91001, chat_type="private", title="Drive WS", creator_user_id=91001)
    tx_id = insert_transaction_with_balance(
        Transaction(
            amount=875.25,
            transaction_type="SENT",
            person_name="Drive Backup Payee",
            transaction_date="2026-12-16",
            workspace_id=ws.id,
            telegram_user_id=91001,
        )
    )
    img_bytes = _make_jpeg_bytes((10, 180, 90))
    src_img = tmp_path / "receipt.jpg"
    src_img.write_bytes(img_bytes)
    finalize_proof_for_transaction(tx_id=tx_id, workspace_id=ws.id, src_path=src_img, file_id="fid_gd1")

    fake_drive = FakeDriveService()
    ts = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    res = backup_database_to_drive(timestamp=ts, drive_service=fake_drive, sync_proofs=True)

    assert res["success"] is True
    assert res["disabled"] is False
    assert res["file_name"] == "payment-2026-12-16-0200.db"
    assert res["proofs_synced"] == 1

    # Verify strict private folder structure (zero public permission calls)
    fake_drive.permissions().create.assert_not_called()
    root_folder = fake_drive.find_folder("PaymentTrackerBackup", "root")
    assert root_folder is not None
    db_folder = fake_drive.find_folder("database", root_folder["id"])
    proofs_folder = fake_drive.find_folder("proofs", root_folder["id"])
    assert db_folder is not None and proofs_folder is not None

    db_files = fake_drive.list_files_in_folder(db_folder["id"])
    assert [f["name"] for f in db_files] == ["payment-2026-12-16-0200.db"]

    # Check SQLite integrity of uploaded bytes
    dl_db = tmp_path / "dl.db"
    dl_db.write_bytes(db_files[0]["data"])
    conn = sqlite3.connect(str(dl_db))
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        row = conn.execute("SELECT person_name, amount FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        assert row == ("Drive Backup Payee", 875.25)
    finally:
        conn.close()

    # Check proof image backed up inside workspace slug subfolder
    ws_folder = fake_drive.find_folder(ws.id, proofs_folder["id"])
    assert ws_folder is not None
    ws_files = fake_drive.list_files_in_folder(ws_folder["id"])
    assert len(ws_files) == 1
    assert ws_files[0]["data"] == img_bytes


def test_gdrive_retention_keeps_14_db_backups_and_preserves_proofs(tmp_path):
    """
    Verification #5:
    - Retention keeps latest 14 database snapshots (`payment-*.db`) and deletes older DB backups.
    - Proof images are evidence and are NEVER automatically deleted by DB retention.
    """
    ws = get_or_create_workspace(chat_id=91002, chat_type="private", title="Retention WS", creator_user_id=91002)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=50.0, transaction_type="SENT", person_name="Evidence Shop", workspace_id=ws.id, telegram_user_id=91002)
    )
    img_bytes = _make_jpeg_bytes((200, 100, 10))
    src_img = tmp_path / "evidence.jpg"
    src_img.write_bytes(img_bytes)
    finalize_proof_for_transaction(tx_id=tx_id, workspace_id=ws.id, src_path=src_img, file_id="fid_ev")

    fake_drive = FakeDriveService()
    for day in range(1, 17):
        res = backup_database_to_drive(
            timestamp=datetime(2026, 12, day, 2, 0, tzinfo=timezone.utc),
            retention_count=14,
            drive_service=fake_drive,
            sync_proofs=True,
        )
        assert res["success"] is True

    remaining = list_drive_backups(drive_service=fake_drive)
    names = [b["name"] for b in remaining]
    assert len(names) == 14
    assert "payment-2026-12-01-0200.db" not in names
    assert "payment-2026-12-02-0200.db" not in names
    assert "payment-2026-12-03-0200.db" in names
    assert "payment-2026-12-16-0200.db" in names

    # Verify proof evidence is still untouched in Drive
    root_folder = fake_drive.find_folder("PaymentTrackerBackup", "root")
    proofs_folder = fake_drive.find_folder("proofs", root_folder["id"])
    ws_folder = fake_drive.find_folder(ws.id, proofs_folder["id"])
    assert len(fake_drive.list_files_in_folder(ws_folder["id"])) == 1


def test_gdrive_restore_protects_live_db_and_isolates_workspaces(tmp_path):
    """
    Verification #6 & Requirement 9:
    - restore_database_from_drive refuses to overwrite live DB unless force=True.
    - With force=True, backs up current DB, verifies integrity, and restores rows.
    - restore_proofs_from_drive preserves workspace directory boundaries (`ws_a` vs `ws_b`).
    """
    ws_a = get_or_create_workspace(chat_id=-10092001, chat_type="group", title="WS Alpha", creator_user_id=92001)
    ws_b = get_or_create_workspace(chat_id=92002, chat_type="private", title="WS Beta", creator_user_id=92002)
    tx_a = insert_transaction_with_balance(
        Transaction(amount=400.0, transaction_type="SENT", person_name="Alpha Vendor", workspace_id=ws_a.id, telegram_user_id=92001)
    )
    tx_b = insert_transaction_with_balance(
        Transaction(amount=900.0, transaction_type="SENT", person_name="Beta Vendor", workspace_id=ws_b.id, telegram_user_id=92002)
    )

    img_a = _make_jpeg_bytes((255, 0, 0))
    img_b = _make_jpeg_bytes((0, 0, 255))
    p_a = tmp_path / "a.jpg"
    p_b = tmp_path / "b.jpg"
    p_a.write_bytes(img_a)
    p_b.write_bytes(img_b)
    finalize_proof_for_transaction(tx_id=tx_a, workspace_id=ws_a.id, src_path=p_a, file_id="fid_a")
    finalize_proof_for_transaction(tx_id=tx_b, workspace_id=ws_b.id, src_path=p_b, file_id="fid_b")

    fake_drive = FakeDriveService()
    res_bkp = backup_database_to_drive(
        timestamp=datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc),
        drive_service=fake_drive,
        sync_proofs=True,
    )
    assert res_bkp["success"] is True

    # Add post-backup tx and verify restore refuses without force=True
    extra_id = insert_transaction_with_balance(
        Transaction(amount=111.0, transaction_type="SENT", person_name="After Backup", workspace_id=ws_a.id, telegram_user_id=92001)
    )
    refused = restore_database_from_drive(force=False, drive_service=fake_drive)
    assert refused["success"] is False
    assert "--force" in refused["error"]
    assert get_transaction_by_id(extra_id, workspace_id=ws_a.id) is not None

    # Restore WITH force=True
    ok_res = restore_database_from_drive(force=True, drive_service=fake_drive)
    assert ok_res["success"] is True
    assert Path(ok_res["pre_restore_backup"]).exists()
    assert get_transaction_by_id(extra_id, workspace_id=ws_a.id) is None
    assert get_transaction_by_id(tx_a, workspace_id=ws_a.id)["person_name"] == "Alpha Vendor"

    # Test scoped proof restore into fresh directory
    fresh_proofs = tmp_path / "restored_proofs"
    res_pr_a = restore_proofs_from_drive(target_proof_dir=fresh_proofs, workspace_slug=ws_a.id, drive_service=fake_drive)
    assert res_pr_a["success"] is True and res_pr_a["downloaded"] == 1
    assert (fresh_proofs / ws_a.id).exists()
    assert not (fresh_proofs / ws_b.id).exists()  # Strict workspace boundary!


def test_backup_and_restore_cli_with_gdrive_flags(tmp_path, capsys, monkeypatch):
    """Verification #4 & #6: backup.py --drive and restore.py --drive CLI commands end-to-end."""
    # 1. Missing creds -> exit code 1 cleanly without crashing
    assert backup_cli.main(["--drive"]) == 1
    assert "[DISABLED]" in capsys.readouterr().out
    assert restore_cli.main(["--drive"]) == 1
    assert "[ERROR]" in capsys.readouterr().out

    ws = get_or_create_workspace(chat_id=93001, chat_type="private", title="CLI Drive WS", creator_user_id=93001)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=222.0, transaction_type="SENT", person_name="Drive CLI Coffee", workspace_id=ws.id, telegram_user_id=93001)
    )
    img_bytes = _make_jpeg_bytes((40, 200, 140))
    src = tmp_path / "cli_gd.jpg"
    src.write_bytes(img_bytes)
    finalize_proof_for_transaction(tx_id=tx_id, workspace_id=ws.id, src_path=src, file_id="fid_cli_gd")

    fake_drive = FakeDriveService()
    monkeypatch.setattr(config, "GDRIVE_CLIENT_ID", "client-123.apps.googleusercontent.com")
    monkeypatch.setattr(config, "GDRIVE_CLIENT_SECRET", "secret-xyz-123456")
    monkeypatch.setattr(config, "GDRIVE_REFRESH_TOKEN", "refresh-tok-123456")

    with patch("services.gdrive_service._get_gdrive_service", return_value=fake_drive):
        assert backup_cli.main(["--drive"]) == 0
        out = capsys.readouterr().out
        assert "[OK] Uploaded database backup" in out
        assert "Google Drive" in out

        assert restore_cli.main(["--drive", "--list"]) == 0
        out_list = capsys.readouterr().out
        assert "payment-" in out_list

        # Remove local proof & delete DB row by adding another, then test --force safety
        tx_row = get_transaction_by_id(tx_id, workspace_id=ws.id)
        local_p = Path(tx_row["proof_image_path"])
        local_p.unlink()
        assert not local_p.exists()

        # Without --force must exit 1 cleanly
        assert restore_cli.main(["--drive"]) == 1
        assert "[FAILED]" in capsys.readouterr().out

        # With --force restores DB & proofs
        assert restore_cli.main(["--drive", "--force"]) == 0
        out_r = capsys.readouterr().out
        assert "[OK] Database restored from" in out_r
        assert "Proof images restored: 1 downloaded" in out_r
        assert local_p.exists() and local_p.read_bytes() == img_bytes


# ==============================================================================
# 2. Bot Resilience Without Credentials + Daily 02:00 IST Scheduler Tests
# ==============================================================================


def test_bot_works_normally_without_azure_or_gdrive_credentials_and_on_drive_failure(tmp_path):
    """
    Verification #7 & Requirement 8:
    - No Azure connection string & no Google credentials: bot still saves payments & local proofs,
      View Proof still works locally, and scheduled 02:00 IST backup job logs cleanly without crash.
    - Simulated Drive failure during backup/proof upload logs error and never blocks local payment/proof saving.
    """
    assert is_gdrive_available() is False
    t = parse_daily_backup_time()
    assert (t.hour, t.minute) == (2, 0)
    assert str(t.tzinfo) == "Asia/Kolkata"

    # Check scheduler job registration uses daily_cloud_backup_job at 02:00 IST
    mock_app = MagicMock()
    mock_app.job_queue = MagicMock()
    register_scheduler_jobs(mock_app)
    daily_calls = mock_app.job_queue.run_daily.call_args_list
    assert any(c.kwargs.get("name") == "daily_cloud_backup_job" and c.kwargs["time"].hour == 2 for c in daily_calls)

    async def _run():
        ctx = MagicMock()
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()
        ctx.bot.send_photo = AsyncMock()
        ctx.user_data = {}

        # Daily backup job with neither Azure nor Drive configured must not raise
        await daily_cloud_backup_job(ctx)

        # Even if Drive raises, payment + local proof finalize cleanly
        user_id = 94001
        chat_id = 94001
        ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Resilient WS", creator_user_id=user_id)
        tx_id = insert_transaction_with_balance(
            Transaction(amount=180.0, transaction_type="SENT", person_name="Local Only Cafe", workspace_id=ws.id, telegram_user_id=user_id)
        )
        img_bytes = _make_jpeg_bytes((150, 150, 20))
        src = tmp_path / "local_only.jpg"
        src.write_bytes(img_bytes)

        res_fail_drive = finalize_proof_for_transaction(
            tx_id=tx_id,
            workspace_id=ws.id,
            src_path=src,
            file_id="fid_local",
            drive_service=FailingDriveService(),
        )
        assert res_fail_drive["success"] is True
        assert res_fail_drive["gdrive_uploaded"] is False
        assert Path(res_fail_drive["local_path"]).read_bytes() == img_bytes

        # View Proof works strictly from local storage
        cb_view = _make_cb_update(user_id=user_id, chat_id=chat_id, data=f"tx_proof:{tx_id}")
        await _dispatch_callback_query(cb_view, ctx)
        assert ctx.bot.send_photo.called
        sent_photo = ctx.bot.send_photo.call_args.kwargs["photo"]
        assert Path(sent_photo.name).read_bytes() == img_bytes

    asyncio.run(_run())


# ==============================================================================
# 3. End-to-End Proof Flows (Way 1 & Way 2) With Google Drive Local+Cloud Sync
# ==============================================================================


def test_both_proof_flows_save_local_and_backup_to_gdrive(monkeypatch):
    """
    Verification #2 & #3:
    - Way 1 (Screenshot first -> Confirm Save) keeps local proof, View Proof serves local file,
      and backs up to Google Drive.
    - Way 2 (Payment first -> /attach or reply) attaches to existing payment with zero duplicates.
    """
    user_id = 95001
    chat_id = 95001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Flows Drive WS", creator_user_id=user_id)
    fake_drive = FakeDriveService()
    monkeypatch.setattr(config, "GDRIVE_CLIENT_ID", "client-abc.apps.googleusercontent.com")
    monkeypatch.setattr(config, "GDRIVE_CLIENT_SECRET", "secret-def-123456")
    monkeypatch.setattr(config, "GDRIVE_REFRESH_TOKEN", "refresh-ghi-123456")

    img_w1 = _make_jpeg_bytes((12, 99, 220))
    img_w2 = _make_jpeg_bytes((220, 88, 12))

    async def _run():
        ctx = MagicMock()
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()
        ctx.bot.send_photo = AsyncMock()
        ctx.user_data = {}

        # Way 1: Screenshot first
        async def _dl1(custom_path, **kwargs):
            Path(custom_path).write_bytes(img_w1)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl1)))
        up1 = _make_tg_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_w1", message_id=4001)
        extracted = Transaction(
            amount=310.0,
            transaction_type="SENT",
            person_name="Drive Store",
            category="Shopping",
            payment_app="GPay",
            reference_number="UTRGD111",
            transaction_date="2026-12-16",
            workspace_id=ws.id,
        )
        with patch("bot.handlers.is_gemini_available", return_value=True), \
             patch("bot.handlers.extract_transaction_with_gemini", return_value=(extracted, 95)), \
             patch("services.gdrive_service._get_gdrive_service", return_value=fake_drive):
            await handle_image(up1, ctx)

        card_kb = up1.message.reply_text.return_value.edit_text.call_args.kwargs["reply_markup"]
        save_cb = card_kb.inline_keyboard[0][0].callback_data
        cb_save = _make_cb_update(user_id=user_id, chat_id=chat_id, data=save_cb)
        with patch("services.gdrive_service._get_gdrive_service", return_value=fake_drive):
            await _dispatch_callback_query(cb_save, ctx)

        pag_1 = get_transactions_paginated(workspace_id=ws.id)
        rows = pag_1["transactions"]
        assert len(rows) == 1
        tx1 = rows[0]
        local_w1 = resolve_local_proof_path(tx1, fetch_from_azure=False)
        assert local_w1 is not None and local_w1.read_bytes() == img_w1

        # Way 2: Payment first by text -> reply with screenshot
        up_txt = _make_tg_update(user_id=user_id, chat_id=chat_id, text="95 snacks", message_id=4010)
        with patch("services.backup_service.export_database_to_json"):
            await handle_text(up_txt, ctx)

        pag_after_txt = get_transactions_paginated(workspace_id=ws.id)
        assert len(pag_after_txt["transactions"]) == 2
        tx2 = pag_after_txt["transactions"][0]

        async def _dl2(custom_path, **kwargs):
            Path(custom_path).write_bytes(img_w2)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl2)))
        bot_reply_msg_id = up_txt.message.reply_text.return_value.message_id
        reply_stub = SimpleNamespace(message_id=bot_reply_msg_id, text=f"Payment Saved! #{tx2['id']}", caption="", from_user=SimpleNamespace(is_bot=True))
        up2 = _make_tg_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_w2", message_id=4011, reply_to_message=reply_stub)
        with patch("services.gdrive_service._get_gdrive_service", return_value=fake_drive):
            await handle_image(up2, ctx)

        pag_final = get_transactions_paginated(workspace_id=ws.id)
        assert len(pag_final["transactions"]) == 2  # No duplicate payment created!
        tx2_updated = get_transaction_by_id(tx2["id"], workspace_id=ws.id)
        assert Path(tx2_updated["proof_image_path"]).read_bytes() == img_w2

        # View Proof for tx2 from local disk (no Drive fetch needed)
        cb_view2 = _make_cb_update(user_id=user_id, chat_id=chat_id, data=f"tx_proof:{tx2['id']}")
        await _dispatch_callback_query(cb_view2, ctx)
        assert ctx.bot.send_photo.called

        # Verify Google Drive proofs folder has both screenshots under workspace slug
        root_folder = fake_drive.find_folder("PaymentTrackerBackup", "root")
        proofs_folder = fake_drive.find_folder("proofs", root_folder["id"])
        ws_folder = fake_drive.find_folder(ws.id, proofs_folder["id"])
        drive_proof_files = fake_drive.list_files_in_folder(ws_folder["id"])
        assert len(drive_proof_files) == 2

    asyncio.run(_run())


def test_gdrive_secrets_redacted_and_placeholders_ignored(monkeypatch):
    """Verification #8: Placeholder Drive creds don't enable Drive; real secrets are masked in logs."""
    monkeypatch.setattr(config, "GDRIVE_CLIENT_ID", "fake-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(config, "GDRIVE_CLIENT_SECRET", "GOCSPX-fakeClientSecretPlaceholder")
    monkeypatch.setattr(config, "GDRIVE_REFRESH_TOKEN", "1//fakeRefreshTokenPlaceholder12345")
    assert is_gdrive_available() is False

    f = config.SensitiveDataFilter()
    sample_secret = "GOCSPX" + "-SampleUnitTestValue999888"
    sample_refresh = "1//" + "SampleUnitTestRefreshToken123456789"
    sample_pk = "-----BEGIN " + "PRIVATE KEY-----abc"
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=f'Err secret={sample_secret} tok={sample_refresh} {{"private_key": "{sample_pk}"}}',
        args=(),
        exc_info=None,
    )
    assert f.filter(rec) is True
    assert "SampleUnitTestValue999888" not in rec.msg
    assert "SampleUnitTestRefreshToken123456789" not in rec.msg
    assert "PRIVATE KEY" not in rec.msg
    assert "[REDACTED_GDRIVE_SECRET]" in rec.msg
    assert "[REDACTED_GDRIVE_REFRESH_TOKEN]" in rec.msg
    assert "[REDACTED_PRIVATE_KEY]" in rec.msg
