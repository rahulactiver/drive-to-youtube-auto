"""One-time helper to generate a Google OAuth2 refresh token for Drive + YouTube."""

import glob
import os
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube.upload",
]


def find_client_secrets() -> str | None:
    for pattern in ("client_secrets.json", "client_secret*.json", "../client_secrets.json", "../client_secret*.json"):
        matches = glob.glob(pattern)
        if matches:
            return matches[0]
    return None


def main() -> None:
    secrets_path = find_client_secrets()
    if secrets_path:
        print(f"Using client secrets file: {secrets_path}")
        flow = InstalledAppFlow.from_client_secrets_file(secrets_path, SCOPES)
    else:
        client_id = input("Enter GOOGLE_CLIENT_ID: ").strip()
        client_secret = input("Enter GOOGLE_CLIENT_SECRET: ").strip()
        client_config = {
            "installed": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        }
        flow = InstalledAppFlow.from_client_config(client_config, SCOPES)

    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    print("\n=== SAVE THIS IN GITHUB SECRETS ===")
    print(f"GOOGLE_REFRESH_TOKEN={creds.refresh_token}")


if __name__ == "__main__":
    main()
