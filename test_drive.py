"""Quick read-only test to verify Google Drive API access to both Manim folders."""

import os
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDERS = {
    "Manim video (rahulactiver)": "1ZiDR2FVosOlu84ZnEaf5vPHb1-f4IxGY",
    "Manim video (shared from fintrik97)": "1LjdWg5cY-rhP1MxHCu9fmzIjCOLlMYPH",
}


def main() -> None:
    client_id = os.environ.get("GOOGLE_CLIENT_ID") or input("GOOGLE_CLIENT_ID: ").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET") or input("GOOGLE_CLIENT_SECRET: ").strip()
    refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN") or input("GOOGLE_REFRESH_TOKEN: ").strip()

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=SCOPES,
    )
    creds.refresh(Request())
    drive = build("drive", "v3", credentials=creds)

    for label, fid in FOLDERS.items():
        print(f"\n--- {label} ({fid}) ---")
        res = (
            drive.files()
            .list(
                q=f"'{fid}' in parents and trashed = false",
                fields="files(id, name, mimeType)",
                pageSize=20,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        for f in res.get("files", []):
            print(f"  - {f['name']} ({f['id']})")


if __name__ == "__main__":
    main()
