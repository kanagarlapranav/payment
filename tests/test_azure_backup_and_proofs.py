import asyncio
import io
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

import config
from bot.auth import _USER_ACTIVE_WORKSPACES
from bot.commands import attach_command, details_command, proof_command, render_transaction_detail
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
from services.azure_backup_service import (
    backup_database_to_azure,
    is_azure_configured,
    list_azure_backups,
    restore_database_from_azure,
    restore_proofs_from_azure,
)
from services.proof_service import finalize_proof_for_transaction, resolve_local_proof_path


# ==============================================================================
# Fake In-Memory Azure Blob Storage Client (Zero Network Calls)
# ==============================================================================

class _FakeDownloadStream:
    def __init__(self, data: bytes):
        self._data = data

    def readall(self) -> bytes:
        return self._data


class _FakeBlobClient:
    def __init__(self, container: "_FakeContainerClient", blob_name: str):
        self._container = container
        self._blob_name = blob_name

    def upload_blob(self, data, overwrite: bool = True, **kwargs):
        if hasattr(data, "read"):
            raw = data.read()
        elif isinstance(data, (bytes, bytearray)):
            raw = bytes(data)
        else:
            raw = bytes(data)
        if not overwrite and self._blob_name in self._container.blobs:
            raise FileExistsError(f"Blob {self._blob_name} already exists")
        self._container.blobs[self._blob_name] = {
            "data": raw,
            "last_modified": datetime.now(timezone.utc),
            "size": len(raw),
        }

    def download_blob(self):
        if self._blob_name not in self._container.blobs:
            raise FileNotFoundError(f"Blob {self._blob_name} not found")
        return _FakeDownloadStream(self._container.blobs[self._blob_name]["data"])


class _FakeContainerClient:
    def __init__(self, name: str):
        self.name = name
        self.created = False
        self.public_access = None
        self.blobs: dict[str, dict] = {}

    def create_container(self, public_access=None):
        self.public_access = public_access
        if self.created:
            err = RuntimeError("ContainerAlreadyExists")
            err.status_code = 409
            raise err
        self.created = True

    def get_blob_client(self, blob_name: str) -> _FakeBlobClient:
        return _FakeBlobClient(self, blob_name)

    def list_blobs(self, name_starts_with: str | None = None):
        items = []
        for b_name, meta in list(self.blobs.items()):
            if name_starts_with and not b_name.startswith(name_starts_with):
                continue
            items.append(
                SimpleNamespace(
                    name=b_name,
                    last_modified=meta.get("last_modified"),
                    size=meta.get("size"),
                )
            )
        return items

    def delete_blob(self, blob_name: str):
        if blob_name not in self.blobs:
            raise FileNotFoundError(f"Blob {blob_name} not found")
        del self.blobs[blob_name]


class FakeBlobServiceClient:
    def __init__(self):
        self.containers: dict[str, _FakeContainerClient] = {}

    def get_container_client(self, container_name: str) -> _FakeContainerClient:
        if container_name not in self.containers:
            self.containers[container_name] = _FakeContainerClient(container_name)
        return self.containers[container_name]


class FailingBlobServiceClient:
    def get_container_client(self, container_name: str):
        raise RuntimeError("Simulated Azure outage")


def _make_jpeg_bytes(color: tuple[int, int, int] = (20, 120, 220), size: tuple[int, int] = (120, 180)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_telegram_update(
    *,
    user_id: int,
    chat_id: int,
    chat_type: str = "private",
    title: str = "Test Ledger",
    text: str | None = None,
    photo_file_id: str | None = None,
    message_id: int = 1001,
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
    chat = SimpleNamespace(id=chat_id, type=chat_type, title=title)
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

    if photo_file_id:
        msg.photo = [SimpleNamespace(file_id=photo_file_id, file_size=4096)]
    else:
        msg.photo = []

    update.effective_user = user
    update.effective_chat = chat
    update.effective_message = msg
    update.message = msg
    update.callback_query = None
    return update


def _make_callback_update(
    *,
    user_id: int,
    chat_id: int,
    data: str,
    chat_type: str = "private",
    title: str = "Test Ledger",
    message_id: int = 2001,
):
    update = MagicMock()
    user = SimpleNamespace(
        id=user_id,
        username=f"user_{user_id}",
        first_name=f"User{user_id}",
        full_name=f"User {user_id}",
        is_bot=False,
    )
    chat = SimpleNamespace(id=chat_id, type=chat_type, title=title)
    msg = MagicMock()
    msg.chat = chat
    msg.chat_id = chat_id
    msg.message_id = message_id
    msg.text = "Card"
    msg.caption = None
    msg.photo = None
    msg.reply_text = AsyncMock()

    query = MagicMock()
    query.data = data
    query.from_user = user
    query.message = msg
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()

    update.effective_user = user
    update.effective_chat = chat
    update.effective_message = msg
    update.message = None
    update.callback_query = query
    return update


@pytest.fixture(autouse=True)
def reset_db_and_proofs(tmp_path, monkeypatch):
    proof_dir = tmp_path / "proofs"
    img_dir = tmp_path / "images"
    proof_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "PROOF_DIR", proof_dir)
    monkeypatch.setattr(config, "IMAGE_DIR", img_dir)
    monkeypatch.setattr(config, "AZURE_STORAGE_CONNECTION_STRING", "")
    _USER_ACTIVE_WORKSPACES.clear()

    with get_db_connection() as conn:
        for tbl in ("transactions", "payment_messages", "pending_proof_uploads", "pending_receipts", "undo_log", "workspace_members", "workspaces"):
            conn.execute(f"DELETE FROM {tbl}")
        conn.execute("DELETE FROM settings WHERE key LIKE 'user_active_ws:%' OR key = 'last_azure_backup_at'")
        conn.commit()
    setup_database()
    yield


# ==============================================================================
# 1. Azure Backup, Retention (14), Missing Env Safety, & Restore Tests
# ==============================================================================

def test_azure_backup_creates_timestamped_snapshot_in_private_container(tmp_path):
    """Manual/daily backup creates valid SQLite snapshot named payment-YYYY-MM-DD-HHMM.db in a private container."""
    ws = get_or_create_workspace(chat_id=70001, chat_type="private", title="Backup WS", creator_user_id=70001)
    tx = Transaction(
        amount=425.50,
        transaction_type="SENT",
        person_name="Azure Backup Merchant",
        transaction_date="2026-12-16",
        workspace_id=ws.id,
        telegram_user_id=70001,
    )
    tx_id = insert_transaction_with_balance(tx)
    assert tx_id is not None

    fake_client = FakeBlobServiceClient()
    ts = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    res = backup_database_to_azure(timestamp=ts, blob_service_client=fake_client, sync_proofs=False)

    assert res["success"] is True
    assert res["disabled"] is False
    assert res["blob_name"] == "payment-2026-12-16-0200.db"

    backup_container = fake_client.get_container_client(config.AZURE_BACKUP_CONTAINER)
    assert backup_container.created is True
    assert backup_container.public_access is None  # Strictly Private container
    assert "payment-2026-12-16-0200.db" in backup_container.blobs

    # Download uploaded bytes and verify valid SQLite DB with exact row
    dl_path = tmp_path / "downloaded_backup.db"
    dl_path.write_bytes(backup_container.blobs["payment-2026-12-16-0200.db"]["data"])
    conn = sqlite3.connect(str(dl_path))
    try:
        assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        row = conn.execute("SELECT person_name, amount FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        assert row == ("Azure Backup Merchant", 425.50)
    finally:
        conn.close()


def test_azure_backup_retention_deletes_beyond_14():
    """Retention keeps only the latest 14 database backups and deletes older backups automatically."""
    ws = get_or_create_workspace(chat_id=70002, chat_type="private", title="Retention WS", creator_user_id=70002)
    insert_transaction_with_balance(
        Transaction(amount=100.0, transaction_type="SENT", person_name="Test", workspace_id=ws.id, telegram_user_id=70002)
    )

    fake_client = FakeBlobServiceClient()
    for day in range(1, 17):  # 16 daily backups
        res = backup_database_to_azure(
            timestamp=datetime(2026, 12, day, 2, 0, tzinfo=timezone.utc),
            retention_count=14,
            blob_service_client=fake_client,
            sync_proofs=False,
        )
        assert res["success"] is True

    remaining = list_azure_backups(blob_service_client=fake_client)
    remaining_names = [b["name"] for b in remaining]
    assert len(remaining_names) == 14
    assert "payment-2026-12-01-0200.db" not in remaining_names
    assert "payment-2026-12-02-0200.db" not in remaining_names
    assert "payment-2026-12-03-0200.db" in remaining_names
    assert "payment-2026-12-16-0200.db" in remaining_names


def test_missing_azure_env_or_upload_failure_does_not_crash_bot(tmp_path):
    """Bot starts/runs and saves payments + local proofs normally even when Azure env vars are missing or failing."""
    assert is_azure_configured("") is False
    assert is_azure_configured("DefaultEndpointsProtocol=https;AccountName=your_storage_account_name;AccountKey=YOUR_AZURE_STORAGE_ACCOUNT_KEY_PLACEHOLDER") is False

    # 1. Missing env vars -> graceful disabled result
    res_disabled = backup_database_to_azure(connection_string="")
    assert res_disabled["success"] is False
    assert res_disabled["disabled"] is True

    # 2. Payment and local proof still save even when Azure fails
    ws = get_or_create_workspace(chat_id=70003, chat_type="private", title="Resilient WS", creator_user_id=70003)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=250.0, transaction_type="SENT", person_name="Local Safe", workspace_id=ws.id, telegram_user_id=70003)
    )
    src_img = tmp_path / "local_rcpt.jpg"
    img_bytes = _make_jpeg_bytes((15, 180, 90))
    src_img.write_bytes(img_bytes)

    failing_client = FailingBlobServiceClient()
    proof_res = finalize_proof_for_transaction(
        tx_id=tx_id,
        workspace_id=ws.id,
        src_path=src_img,
        file_id="tg_local_only",
        ext=".jpg",
        blob_service_client=failing_client,
    )
    assert proof_res["success"] is True
    assert proof_res["azure_uploaded"] is False
    assert Path(proof_res["local_path"]).read_bytes() == img_bytes

    saved = get_transaction_by_id(tx_id, workspace_id=ws.id)
    assert saved["proof_image_path"] == proof_res["local_path"]

    # 3. Failing DB backup returns error gracefully without raising
    res_fail = backup_database_to_azure(blob_service_client=failing_client)
    assert res_fail["success"] is False
    assert res_fail["disabled"] is False
    assert "Simulated Azure outage" in res_fail["error"]


def test_restore_db_and_proofs_from_azure(tmp_path):
    """Restores SQLite database and proof images from Azure Blob Storage onto a fresh VM path."""
    ws = get_or_create_workspace(chat_id=70004, chat_type="private", title="Restore WS", creator_user_id=70004)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=999.0, transaction_type="RECEIVED", person_name="Client", workspace_id=ws.id, telegram_user_id=70004)
    )
    img_bytes = _make_jpeg_bytes((200, 50, 50))
    src_img = tmp_path / "proof_src.jpg"
    src_img.write_bytes(img_bytes)

    fake_client = FakeBlobServiceClient()
    p_res = finalize_proof_for_transaction(
        tx_id=tx_id, workspace_id=ws.id, src_path=src_img, file_id="old_bot_fid", ext=".jpg", blob_service_client=fake_client
    )
    assert p_res["azure_uploaded"] is True

    b_res = backup_database_to_azure(
        timestamp=datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc),
        blob_service_client=fake_client,
    )
    assert b_res["success"] is True

    # Simulate brand-new VM directories
    new_db_path = tmp_path / "new_vm" / "database.sqlite3"
    new_proof_dir = tmp_path / "new_vm" / "proofs"

    db_restore = restore_database_from_azure(target_db_path=new_db_path, blob_service_client=fake_client)
    assert db_restore["success"] is True
    assert new_db_path.exists()

    proof_restore = restore_proofs_from_azure(target_proof_dir=new_proof_dir, blob_service_client=fake_client)
    assert proof_restore["success"] is True
    assert proof_restore["downloaded"] == 1

    # Verify restored DB row resolves to restored proof file inside new_proof_dir
    conn = sqlite3.connect(str(new_db_path))
    conn.row_factory = sqlite3.Row
    try:
        restored_row = dict(conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone())
    finally:
        conn.close()

    with patch.object(config, "PROOF_DIR", new_proof_dir):
        resolved = resolve_local_proof_path(restored_row, fetch_from_azure=False)
        assert resolved is not None
        assert resolved.exists()
        assert resolved.read_bytes() == img_bytes


# ==============================================================================
# 2. Way 1 (Screenshot First) & Way 2 (Payment First) End-to-End Flows
# ==============================================================================

def test_way1_screenshot_first_saves_payment_and_proof_and_views_back(tmp_path):
    """Way 1: Screenshot -> Gemini extraction -> Save -> proof saved & returned on view."""
    user_id = 81001
    chat_id = 81001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Way1 WS", creator_user_id=user_id)
    img_bytes = _make_jpeg_bytes((11, 22, 33))
    fake_client = FakeBlobServiceClient()

    async def _run():
        up = _make_telegram_update(user_id=user_id, chat_id=chat_id, photo_file_id="tg_photo_way1", message_id=501)
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        async def _fake_download(custom_path, **kwargs):
            Path(custom_path).write_bytes(img_bytes)

        mock_tg_file = MagicMock()
        mock_tg_file.download_to_drive = AsyncMock(side_effect=_fake_download)
        ctx.bot.get_file = AsyncMock(return_value=mock_tg_file)

        extracted_tx = Transaction(
            amount=350.0,
            transaction_type="SENT",
            person_name="Blue Tokai Coffee",
            payment_app="Google Pay",
            reference_number="UTRWAY10001",
            category="Food & Dining",
        )

        with patch("bot.handlers.is_gemini_available", return_value=True), \
             patch("bot.handlers.extract_transaction_with_gemini", return_value=(extracted_tx, 95)), \
             patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await handle_image(up, ctx)

        # Transient IMAGE_DIR file must be cleaned up, while card shows confirmation buttons
        assert list(config.IMAGE_DIR.glob("*")) == []
        status_msg = up.message.reply_text.return_value
        assert status_msg.edit_text.called
        card_markup = status_msg.edit_text.call_args.kwargs["reply_markup"]
        save_cb = card_markup.inline_keyboard[0][0].callback_data
        assert save_cb.startswith("save_p:")

        # Confirm Save
        cb_up = _make_callback_update(user_id=user_id, chat_id=chat_id, data=save_cb)
        with patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await _dispatch_callback_query(cb_up, ctx)

        txs = get_transactions_paginated(workspace_id=ws.id)["transactions"]
        assert len(txs) == 1
        saved_tx = txs[0]
        assert saved_tx["amount"] == 350.0
        assert saved_tx["proof_file_id"] == "tg_photo_way1"
        assert saved_tx["proof_image_path"]
        assert Path(saved_tx["proof_image_path"]).read_bytes() == img_bytes
        assert saved_tx["proof_blob_name"]
        assert saved_tx["proof_blob_name"] in fake_client.get_container_client(config.AZURE_PROOF_CONTAINER).blobs

        # View payment detail -> has View Proof button -> sends exact same image
        detail_text, detail_kb = render_transaction_detail(saved_tx["id"], workspace_id=ws.id, role="owner")
        assert "✅ Attached" in detail_text
        cb_list = [b.callback_data for r in detail_kb.inline_keyboard for b in r]
        assert f"tx_proof:{saved_tx['id']}" in cb_list

        proof_cb_up = _make_callback_update(user_id=user_id, chat_id=chat_id, data=f"tx_proof:{saved_tx['id']}")
        await _dispatch_callback_query(proof_cb_up, ctx)
        assert ctx.bot.send_photo.called

    asyncio.run(_run())


def test_way2_payment_first_then_reply_attaches_without_duplicate():
    """Way 2 (Reply): Manual payment first, then reply with screenshot attaches proof with zero duplicates."""
    user_id = 82001
    chat_id = 82001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Way2 WS", creator_user_id=user_id)
    img_bytes = _make_jpeg_bytes((44, 55, 66))
    fake_client = FakeBlobServiceClient()

    async def _run():
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        # 1. Create manual payment by text
        up_text = _make_telegram_update(user_id=user_id, chat_id=chat_id, text="250 lunch cafe", message_id=601)
        await handle_text(up_text, ctx)

        txs = get_transactions_paginated(workspace_id=ws.id)["transactions"]
        assert len(txs) == 1
        tx_id = txs[0]["id"]
        bot_reply_msg_id = up_text.message.reply_text.return_value.message_id

        # 2. Reply to that payment message with screenshot
        reply_obj = SimpleNamespace(message_id=bot_reply_msg_id, text=f"Payment Saved! #{tx_id}", caption="", from_user=SimpleNamespace(is_bot=True))
        up_img = _make_telegram_update(
            user_id=user_id, chat_id=chat_id, photo_file_id="tg_photo_way2", message_id=602, reply_to_message=reply_obj
        )

        async def _fake_download(custom_path, **kwargs):
            Path(custom_path).write_bytes(img_bytes)

        mock_tg_file = MagicMock()
        mock_tg_file.download_to_drive = AsyncMock(side_effect=_fake_download)
        ctx.bot.get_file = AsyncMock(return_value=mock_tg_file)

        with patch("bot.handlers.extract_transaction_with_gemini") as mock_gem, \
             patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await handle_image(up_img, ctx)
            mock_gem.assert_not_called()  # Must not parse as duplicate receipt

        txs_after = get_transactions_paginated(workspace_id=ws.id)["transactions"]
        assert len(txs_after) == 1  # No duplicate created!
        updated = get_transaction_by_id(tx_id, workspace_id=ws.id)
        assert Path(updated["proof_image_path"]).read_bytes() == img_bytes
        assert updated["proof_file_id"] == "tg_photo_way2"

        # 3. Run /details <id> -> sends detail + proof image automatically
        up_det = _make_telegram_update(user_id=user_id, chat_id=chat_id, text=f"/details {tx_id}", message_id=603)
        ctx.args = [str(tx_id)]
        await details_command(up_det, ctx)
        assert up_det.message.reply_text.called
        assert ctx.bot.send_photo.called

    asyncio.run(_run())


def test_way2_select_payment_via_attach_command_and_safe_replacement():
    """Way 2 (Select payment) + Requirement 7 (asking confirmation before replacing existing proof)."""
    user_id = 83001
    chat_id = 83001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Way2 Select WS", creator_user_id=user_id)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=500.0, transaction_type="SENT", person_name="Metro Card", workspace_id=ws.id, telegram_user_id=user_id)
    )
    img1 = _make_jpeg_bytes((10, 10, 200))
    img2 = _make_jpeg_bytes((200, 10, 10))
    fake_client = FakeBlobServiceClient()

    async def _run():
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.args = [str(tx_id)]
        ctx.bot = MagicMock()
        ctx.bot.send_photo = AsyncMock()

        # 1. Select payment with /attach <id>
        up_att = _make_telegram_update(user_id=user_id, chat_id=chat_id, text=f"/attach {tx_id}", message_id=701)
        await attach_command(up_att, ctx)
        assert ctx.user_data.get("action") == "waiting_attach_proof"
        assert ctx.user_data.get("attach_tx_id") == tx_id

        # 2. Send first screenshot
        up_img1 = _make_telegram_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_1", message_id=702)

        async def _dl1(custom_path, **kwargs):
            Path(custom_path).write_bytes(img1)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl1)))
        with patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await handle_image(up_img1, ctx)

        assert Path(get_transaction_by_id(tx_id, workspace_id=ws.id)["proof_image_path"]).read_bytes() == img1

        # 3. Select same payment again and send second screenshot -> bot asks Replace vs Keep
        ctx.args = [str(tx_id)]
        await attach_command(up_att, ctx)
        up_img2 = _make_telegram_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_2", message_id=703)

        async def _dl2(custom_path, **kwargs):
            Path(custom_path).write_bytes(img2)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl2)))
        with patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await handle_image(up_img2, ctx)

        # Must still have img1 until confirmed!
        assert Path(get_transaction_by_id(tx_id, workspace_id=ws.id)["proof_image_path"]).read_bytes() == img1

        prompt_msg = up_img2.message.reply_text.return_value
        replace_kb = prompt_msg.edit_text.call_args.kwargs["reply_markup"]
        replace_cb = replace_kb.inline_keyboard[0][0].callback_data
        assert replace_cb.startswith("proof_replace:")

        # Confirm replace
        cb_rep = _make_callback_update(user_id=user_id, chat_id=chat_id, data=replace_cb)
        with patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
            await _dispatch_callback_query(cb_rep, ctx)

        updated = get_transaction_by_id(tx_id, workspace_id=ws.id)
        assert Path(updated["proof_image_path"]).read_bytes() == img2
        assert updated["proof_file_id"] == "fid_2"

    asyncio.run(_run())


def test_unmatched_screenshot_preserved_and_attachable():
    """Requirement 8: Unmatched/unreadable screenshot is not silently lost; user is warned and can attach it."""
    user_id = 84001
    chat_id = 84001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Unmatched WS", creator_user_id=user_id)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=75.0, transaction_type="SENT", person_name="Tea Stall", workspace_id=ws.id, telegram_user_id=user_id)
    )
    img_bytes = _make_jpeg_bytes((80, 80, 80))

    async def _run():
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()

        async def _dl(custom_path, **kwargs):
            Path(custom_path).write_bytes(img_bytes)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl)))

        up_img = _make_telegram_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_unreadable", message_id=801)
        with patch("bot.handlers.is_gemini_available", return_value=False), \
             patch("bot.handlers.perform_ocr_async", AsyncMock(return_value="")):
            await handle_image(up_img, ctx)

        status_msg = up_img.message.reply_text.return_value
        delivered_text = status_msg.edit_text.call_args.args[0]
        delivered_kb = status_msg.edit_text.call_args.kwargs["reply_markup"]
        assert "Screenshot saved safely" in delivered_text
        pick_cb = delivered_kb.inline_keyboard[0][0].callback_data
        assert pick_cb.startswith("proof_pick_list:")
        token = pick_cb.split(":")[1]

        # User attaches the preserved image to existing payment tx_id
        cb_sel = _make_callback_update(user_id=user_id, chat_id=chat_id, data=f"proof_attach_sel:{token}:{tx_id}")
        await _dispatch_callback_query(cb_sel, ctx)

        updated = get_transaction_by_id(tx_id, workspace_id=ws.id)
        assert Path(updated["proof_image_path"]).read_bytes() == img_bytes

    asyncio.run(_run())


def test_old_payment_without_proof_and_workspace_rbac_isolation(tmp_path):
    """
    Verification #5 & #6:
    - Old payments without screenshots still open cleanly without error.
    - Cross-workspace users cannot view or attach proofs across workspaces.
    - Viewers can view proof in their workspace (read-only) but cannot attach/replace proofs.
    """
    owner_a = 85001
    viewer_a = 85002
    user_b = 85003
    group_a_chat = -10085001
    ws_a = get_or_create_workspace(chat_id=group_a_chat, chat_type="group", title="WS Alpha", creator_user_id=owner_a)
    add_workspace_member(ws_a.id, owner_a, role="owner")
    add_workspace_member(ws_a.id, viewer_a, role="viewer")

    get_or_create_workspace(chat_id=user_b, chat_type="private", title="WS Beta", creator_user_id=user_b)

    # 1. Old payment without screenshot
    old_tx_id = insert_transaction_with_balance(
        Transaction(amount=120.0, transaction_type="SENT", person_name="Legacy Payee", workspace_id=ws_a.id, telegram_user_id=owner_a)
    )
    old_text, old_kb = render_transaction_detail(old_tx_id, workspace_id=ws_a.id, role="viewer")
    assert "Legacy Payee" in old_text
    assert "None" in old_text
    assert not any(b.callback_data.startswith("tx_proof:") for r in old_kb.inline_keyboard for b in r)

    # 2. Payment with screenshot in WS Alpha
    proved_tx_id = insert_transaction_with_balance(
        Transaction(amount=600.0, transaction_type="SENT", person_name="Alpha Vendor", workspace_id=ws_a.id, telegram_user_id=owner_a)
    )
    src_img = tmp_path / "alpha_proof.jpg"
    img_bytes = _make_jpeg_bytes((123, 45, 67))
    src_img.write_bytes(img_bytes)
    finalize_proof_for_transaction(tx_id=proved_tx_id, workspace_id=ws_a.id, src_path=src_img, file_id="alpha_fid")

    async def _run():
        ctx = MagicMock()
        ctx.bot = MagicMock()
        ctx.bot.send_photo = AsyncMock()
        ctx.user_data = {}

        # Viewer in WS Alpha CAN view proof
        cb_viewer_view = _make_callback_update(
            user_id=viewer_a, chat_id=group_a_chat, chat_type="group", data=f"tx_proof:{proved_tx_id}"
        )
        await _dispatch_callback_query(cb_viewer_view, ctx)
        assert ctx.bot.send_photo.called

        # Viewer in WS Alpha CANNOT attach proof (read-only)
        cb_viewer_attach = _make_callback_update(
            user_id=viewer_a, chat_id=group_a_chat, chat_type="group", data=f"attach_tx:{old_tx_id}"
        )
        await _dispatch_callback_query(cb_viewer_attach, ctx)
        assert cb_viewer_attach.callback_query.answer.called
        assert "restricted" in str(cb_viewer_attach.callback_query.answer.call_args).lower()

        # User B from WS Beta CANNOT view WS Alpha's proof
        ctx.bot.send_photo.reset_mock()
        cb_cross = _make_callback_update(
            user_id=user_b, chat_id=user_b, chat_type="private", data=f"tx_proof:{proved_tx_id}"
        )
        await _dispatch_callback_query(cb_cross, ctx)
        ctx.bot.send_photo.assert_not_called()
        assert "not found" in str(cb_cross.callback_query.answer.call_args).lower()

        # User B running /proof <proved_tx_id> is also denied
        up_cross_cmd = _make_telegram_update(user_id=user_b, chat_id=user_b, text=f"/proof {proved_tx_id}")
        ctx.args = [str(proved_tx_id)]
        await proof_command(up_cross_cmd, ctx)
        ctx.bot.send_photo.assert_not_called()
        assert "not found" in str(up_cross_cmd.message.reply_text.call_args).lower()

    asyncio.run(_run())


def test_azure_credentials_redacted_by_sensitive_filter():
    """Verify Azure AccountKey and SharedAccessSignature are masked in log records."""
    import logging
    from config import SensitiveDataFilter

    f = SensitiveDataFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed conn: DefaultEndpointsProtocol=https;AccountName=demo;AccountKey=SuperSecretBase64Key==;EndpointSuffix=core.windows.net",
        args=(),
        exc_info=None,
    )
    assert f.filter(rec) is True
    assert "SuperSecretBase64Key==" not in rec.msg
    assert "[REDACTED_AZURE_KEY]" in rec.msg


def test_backup_and_restore_cli_entry_points(tmp_path, capsys):
    """Verify backup.py main() and restore.py main() CLI flags end-to-end with mocked Blob client."""
    import backup as backup_cli
    import restore as restore_cli

    # 1. Missing Azure credentials -> exit code 1 cleanly without crashing
    assert backup_cli.main([]) == 1
    assert "[DISABLED]" in capsys.readouterr().out
    assert restore_cli.main([]) == 1
    assert "[ERROR]" in capsys.readouterr().out

    # Create sample tx + proof image
    user_id = 86001
    ws = get_or_create_workspace(chat_id=user_id, chat_type="private", title="CLI WS", creator_user_id=user_id)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=515.0, transaction_type="SENT", person_name="CLI Cafe", workspace_id=ws.id, telegram_user_id=user_id)
    )
    img_bytes = _make_jpeg_bytes((45, 190, 90))
    src_img = tmp_path / "cli_proof.jpg"
    src_img.write_bytes(img_bytes)

    fake_client = FakeBlobServiceClient()
    conn_str = "DefaultEndpointsProtocol=https;AccountName=demo;AccountKey=DummyKey==;EndpointSuffix=core.windows.net"

    with patch.object(config, "AZURE_STORAGE_CONNECTION_STRING", conn_str), \
         patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
        res_attach = finalize_proof_for_transaction(tx_id=tx_id, workspace_id=ws.id, src_path=src_img, file_id="cli_fid")
        assert res_attach["success"] is True

        # 2. Manual backup CLI succeeds
        assert backup_cli.main([]) == 0
        out_bkp = capsys.readouterr().out
        assert "[OK] Uploaded database backup" in out_bkp

        # 3. Restore --list shows the uploaded backup
        assert restore_cli.main(["--list"]) == 0
        out_list = capsys.readouterr().out
        assert "payment-" in out_list

        # 4. Wipe proof file & tx from DB, then restore via restore.py --force
        tx_before = get_transaction_by_id(tx_id, workspace_id=ws.id)
        proof_file = Path(tx_before["proof_image_path"])
        blob_name = tx_before["proof_blob_name"]
        proof_file.unlink()
        assert not proof_file.exists()

        extra_id = insert_transaction_with_balance(
            Transaction(amount=9999.0, transaction_type="SENT", person_name="Post-Backup", workspace_id=ws.id, telegram_user_id=user_id)
        )
        assert get_transaction_by_id(extra_id, workspace_id=ws.id) is not None

        assert restore_cli.main(["--db-only", "--force"]) == 0
        out_db_only = capsys.readouterr().out
        assert "[OK] Database restored from" in out_db_only
        assert get_transaction_by_id(extra_id, workspace_id=ws.id) is None

        # Full restore downloads missing proof image too
        assert restore_cli.main(["--force"]) == 0
        out_full = capsys.readouterr().out
        assert "Proof images restored:" in out_full
        restored_proof = Path(config.PROOF_DIR) / blob_name
        assert restored_proof.exists()
        assert restored_proof.read_bytes() == img_bytes


def test_proof_keep_and_on_demand_azure_blob_download(tmp_path):
    """
    Verify:
    - Tapping proof_keep cancels replacement and preserves the original screenshot untouched.
    - When local proof file is missing, resolve_local_proof_path and send_transaction_proof fetch it from Azure Blob.
    """
    from services.proof_service import send_transaction_proof

    user_id = 87001
    chat_id = 87001
    ws = get_or_create_workspace(chat_id=chat_id, chat_type="private", title="Keep/Blob WS", creator_user_id=user_id)
    tx_id = insert_transaction_with_balance(
        Transaction(amount=333.0, transaction_type="SENT", person_name="Metro Card", workspace_id=ws.id, telegram_user_id=user_id)
    )
    img1 = _make_jpeg_bytes((15, 75, 200))
    img2 = _make_jpeg_bytes((220, 40, 40))

    fake_client = FakeBlobServiceClient()
    conn_str = "DefaultEndpointsProtocol=https;AccountName=demo;AccountKey=DummyKey==;EndpointSuffix=core.windows.net"

    src1 = tmp_path / "orig.jpg"
    src1.write_bytes(img1)
    with patch.object(config, "AZURE_STORAGE_CONNECTION_STRING", conn_str), \
         patch("services.azure_backup_service.get_blob_service_client", return_value=fake_client):
        attach_res = finalize_proof_for_transaction(tx_id=tx_id, workspace_id=ws.id, src_path=src1, file_id="fid_orig")
        assert attach_res["azure_uploaded"] is True

    async def _run():
        ctx = MagicMock()
        ctx.user_data = {}
        ctx.bot = MagicMock()
        ctx.bot.send_chat_action = AsyncMock()
        ctx.bot.send_photo = AsyncMock()

        async def _dl2(custom_path, **kwargs):
            Path(custom_path).write_bytes(img2)

        ctx.bot.get_file = AsyncMock(return_value=SimpleNamespace(download_to_drive=AsyncMock(side_effect=_dl2)))

        # Trigger replacement prompt via /attach + photo
        up_att = _make_telegram_update(user_id=user_id, chat_id=chat_id, text=f"/attach {tx_id}")
        ctx.args = [str(tx_id)]
        await attach_command(up_att, ctx)

        up_img2 = _make_telegram_update(user_id=user_id, chat_id=chat_id, photo_file_id="fid_new", message_id=901)
        await handle_image(up_img2, ctx)

        prompt_msg = up_img2.message.reply_text.return_value
        replace_kb = prompt_msg.edit_text.call_args.kwargs["reply_markup"]
        keep_cb = next(
            b.callback_data
            for row in replace_kb.inline_keyboard
            for b in row
            if b.callback_data.startswith("proof_keep:")
        )

        # User clicks "Keep Existing"
        cb_keep = _make_callback_update(user_id=user_id, chat_id=chat_id, data=keep_cb)
        await _dispatch_callback_query(cb_keep, ctx)

        tx_after_keep = get_transaction_by_id(tx_id, workspace_id=ws.id)
        local_proof = Path(tx_after_keep["proof_image_path"])
        assert local_proof.exists()
        assert local_proof.read_bytes() == img1
        assert tx_after_keep["proof_file_id"] == "fid_orig"

        # Delete local proof file to simulate fresh disk, then verify on-demand Blob download fallback
        local_proof.unlink()
        assert not local_proof.exists()

        with patch.object(config, "AZURE_STORAGE_CONNECTION_STRING", conn_str):
            restored_path = resolve_local_proof_path(tx_after_keep, fetch_from_azure=True, blob_service_client=fake_client)
            assert restored_path is not None and restored_path.exists()
            assert restored_path.read_bytes() == img1

            restored_path.unlink()
            sent_ok = await send_transaction_proof(
                ctx.bot, chat_id, tx_after_keep, blob_service_client=fake_client
            )
            assert sent_ok is True
            assert ctx.bot.send_photo.called

    asyncio.run(_run())
