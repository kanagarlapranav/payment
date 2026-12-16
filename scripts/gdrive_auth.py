#!/usr/bin/env python3
"""
One-Time Google Drive OAuth 2.0 Setup Helper for Payment Tracker.

Run this script on your local computer (with a web browser) using your
Google Cloud OAuth Client ID and Client Secret (Application type: Desktop app).
It opens Google's consent screen once and prints the GDRIVE_REFRESH_TOKEN
to paste into your Azure VM's protected `.env` file (`chmod 600 .env`).

Never commit client secrets or refresh tokens to git.

Usage:
    python scripts/gdrive_auth.py
"""

import argparse
import os
import sys


SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Obtain a Google Drive OAuth2 refresh token for Payment Tracker backups."
    )
    parser.add_argument("--client-id", default=os.getenv("GDRIVE_CLIENT_ID", ""), help="Google OAuth Client ID")
    parser.add_argument(
        "--client-secret", default=os.getenv("GDRIVE_CLIENT_SECRET", ""), help="Google OAuth Client Secret"
    )
    parser.add_argument(
        "--client-secrets-file",
        default=None,
        help="Path to downloaded client_secret_*.json from Google Cloud Console",
    )
    args = parser.parse_args(argv)

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("[ERROR] google-auth-oauthlib is not installed. Run: pip install -r requirements.txt")
        return 1

    if args.client_secrets_file:
        if not os.path.exists(args.client_secrets_file):
            print(f"[ERROR] File not found: {args.client_secrets_file}")
            return 1
        flow = InstalledAppFlow.from_client_secrets_file(args.client_secrets_file, scopes=SCOPES)
        client_id = flow.client_config.get("client_id", "")
        client_secret = flow.client_config.get("client_secret", "")
    else:
        client_id = (args.client_id or input("Enter GDRIVE_CLIENT_ID: ")).strip()
        client_secret = (args.client_secret or input("Enter GDRIVE_CLIENT_SECRET: ")).strip()
        if not client_id or not client_secret:
            print("[ERROR] Both Client ID and Client Secret are required.")
            return 1
        client_config = {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        }
        flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)

    print("\nOpening browser for Google Drive consent (drive.file private scope)...")
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")

    if not getattr(creds, "refresh_token", None):
        print(
            "\n[WARN] Google did not return a refresh_token. "
            "Revoke prior app access at https://myaccount.google.com/permissions and re-run."
        )
        return 1

    print("\n" + "=" * 70)
    print("SUCCESS! Copy these lines into /home/azureuser/payment/.env on your VM:")
    print("=" * 70)
    print(f"GDRIVE_CLIENT_ID={client_id}")
    print(f"GDRIVE_CLIENT_SECRET={client_secret}")
    print(f"GDRIVE_REFRESH_TOKEN={creds.refresh_token}")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())
