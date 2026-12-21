"""One-time Google OAuth setup for Google Drive + YouTube Data API v3.

Place your Google Cloud Desktop OAuth `credentials.json` in the project root, then run:
    python scripts/setup_auth.py
"""
import base64
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

ROOT = Path(__file__).resolve().parent.parent
CREDS_FILE = ROOT / "credentials.json"
TOKEN_FILE = ROOT / "token.json"

SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def main() -> None:
    if not CREDS_FILE.exists():
        raise SystemExit(
            f"Missing {CREDS_FILE}.\n"
            "Download your Desktop OAuth client JSON from Google Cloud Console "
            "and save it as `credentials.json` in the project root."
        )

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_FILE), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    b64 = base64.b64encode(TOKEN_FILE.read_bytes()).decode("ascii")
    out_b64 = ROOT / "token.b64"
    out_b64.write_text(b64, encoding="utf-8")

    print("\nSaved token.json and token.b64!")
    print("Copy the contents of `token.b64` into GitHub Secret: GOOGLE_TOKEN_B64")
    print("(NEVER commit credentials.json, token.json, or token.b64 to git.)")


if __name__ == "__main__":
    main()
