import unittest
import os
import re
import subprocess
import logging
from config import SensitiveDataFilter
from ocr.gemini_vision import get_effective_gemini_api_key

class TestNoSecrets(unittest.TestCase):
    """
    Scans tracked source files and verifies credential masking and secret protection.
    """

    TELEGRAM_TOKEN_REGEX = re.compile(r'\b\d{8,11}:[A-Za-z0-9_-]{35}\b')
    AIZA_KEY_REGEX = re.compile(r'\bAIza[0-9A-Za-z_-]{35}\b')
    GDRIVE_SECRET_REGEX = re.compile(r'\bGOCSPX-[A-Za-z0-9_-]{15,}\b')
    GDRIVE_REFRESH_REGEX = re.compile(r'\b1//[A-Za-z0-9_-]{20,}\b')
    AZURE_KEY_REGEX = re.compile(r'AccountKey=([A-Za-z0-9+/]{40,}={0,2})', re.IGNORECASE)
    PRIVATE_KEY_REGEX = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----', re.IGNORECASE)

    # Allowed dummy/test placeholders that should not fail scans
    ALLOWED_TEST_TOKENS = {
        "123456789:AAFakePlaceholderBotTokenForTest35",
        "AIzaSyFakePlaceholderGeminiApiKeyForTest35",
        "123456789:AA" + "0" * 33,
        "AIza" + "0" * 35,
    }

    def test_no_secrets_in_tracked_files(self):
        """
        Scans all tracked git files to ensure no live credentials remain in source code.
        Note: Only tracked files are verified in repository history; untracked local .env and
        local databases remain safely excluded by .gitignore.
        """
        try:
            tracked_files = subprocess.check_output(['git', 'ls-files'], text=True).splitlines()
        except Exception:
            # Fallback if git is unavailable
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            tracked_files = []
            for root, dirs, files in os.walk(repo_root):
                if any(ignored in root for ignored in ['venv', '.git', '__pycache__', '.pytest_cache']):
                    continue
                for f in files:
                    tracked_files.append(os.path.relpath(os.path.join(root, f), repo_root))

        violations = []
        for rel_path in tracked_files:
            # Skip test files and fixtures from scanning themselves if they reference pattern checks
            if rel_path in ("tests/test_no_secrets.py", "tests/fixtures/test_ocr_run.jpg"):
                continue

            if not os.path.exists(rel_path) or not os.path.isfile(rel_path):
                continue

            try:
                with open(rel_path, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()
            except Exception:
                continue

            # Check for Telegram bot tokens
            for match in self.TELEGRAM_TOKEN_REGEX.finditer(content):
                token = match.group(0)
                if token not in self.ALLOWED_TEST_TOKENS:
                    violations.append(f"{rel_path}: Leaked Telegram token pattern found ({token[:6]}...)")

            # Check for Google AIza API keys
            for match in self.AIZA_KEY_REGEX.finditer(content):
                key = match.group(0)
                if key not in self.ALLOWED_TEST_TOKENS:
                    violations.append(f"{rel_path}: Leaked AIza key pattern found ({key[:6]}...)")

            # Check for Google OAuth client secrets & refresh tokens (excluding fake/placeholder values)
            for match in self.GDRIVE_SECRET_REGEX.finditer(content):
                sec = match.group(0)
                if "placeholder" not in sec.lower() and "fake" not in sec.lower():
                    violations.append(f"{rel_path}: Leaked Google OAuth client secret pattern found")

            for match in self.GDRIVE_REFRESH_REGEX.finditer(content):
                tok = match.group(0)
                if "placeholder" not in tok.lower() and "fake" not in tok.lower():
                    violations.append(f"{rel_path}: Leaked Google OAuth refresh token pattern found")

            # Check for Azure Storage AccountKey strings (excluding explicit placeholders)
            for match in self.AZURE_KEY_REGEX.finditer(content):
                key_val = match.group(1)
                if "placeholder" not in key_val.lower() and not set(key_val) <= {"0", "X", "x", "="}:
                    violations.append(f"{rel_path}: Leaked Azure Storage AccountKey pattern found")

            # Check for Private keys
            if self.PRIVATE_KEY_REGEX.search(content):
                violations.append(f"{rel_path}: Private key block found")

        self.assertEqual(
            violations,
            [],
            f"Sensitive credentials detected in tracked files:\n" + "\n".join(violations)
        )

    def test_no_production_data_or_unprotected_backups_tracked(self):
        """
        P0-1/P0-N10: Verifies no raw SQLite databases or sensitive backup files are tracked in git.
        Fails on any tracked data/*.sqlite3*, data/*.json, *.before-migration (excluding .gitkeep).
        Note: Only tracked git files are checked; untracked local .env/DB files are guarded by .gitignore.
        """
        try:
            tracked_files = subprocess.check_output(['git', 'ls-files'], text=True).splitlines()
        except Exception:
            return

        forbidden_data_files = []
        for path in tracked_files:
            norm = path.replace("\\", "/")
            if norm.endswith(".gitkeep"):
                continue
            if norm.startswith("data/") or ".sqlite3" in norm or ".db" in norm or "before-migration" in norm:
                forbidden_data_files.append(norm)

        self.assertEqual(
            forbidden_data_files,
            [],
            f"Sensitive production data or backup files tracked in git: {forbidden_data_files}"
        )

    def test_log_filter_masks_telegram_token(self):
        """Verifies that SensitiveDataFilter masks Telegram bot tokens in log messages and args."""
        log_filter = SensitiveDataFilter()
        dummy_token = "123456789:AA" + ("0" * 33)
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname=__file__,
            lineno=10,
            msg=f"Sending request to bot with token {dummy_token} now",
            args=(),
            exc_info=None
        )
        self.assertTrue(log_filter.filter(record))
        self.assertNotIn(dummy_token, record.msg)
        self.assertIn("[REDACTED_TELEGRAM_TOKEN]", record.msg)

    def test_log_filter_masks_aiza_key(self):
        """Verifies that SensitiveDataFilter masks AIza keys in log messages and args."""
        log_filter = SensitiveDataFilter()
        dummy_key = "AIza" + ("0" * 35)
        record = logging.LogRecord(
            name="test_logger",
            level=logging.INFO,
            pathname=__file__,
            lineno=20,
            msg="Gemini key is %s",
            args=(dummy_key,),
            exc_info=None
        )
        self.assertTrue(log_filter.filter(record))
        self.assertNotIn(dummy_key, str(record.args))
        self.assertIn("[REDACTED_API_KEY]", str(record.args))

    def test_get_effective_gemini_api_key_rejects_disabled(self):
        """Verifies that DISABLED, NONE, and NULL are recognized as no key."""
        from unittest.mock import patch
        for val in ["DISABLED", "NONE", "NULL", "none", "null", "disabled"]:
            with patch('ocr.gemini_vision.GEMINI_API_KEY', val):
                self.assertEqual(get_effective_gemini_api_key(), "")

if __name__ == '__main__':
    unittest.main()
