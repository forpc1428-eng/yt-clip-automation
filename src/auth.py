import base64
import json
import os
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .utils import ROOT_DIR

SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]


def load_google_credentials(token_path: Path | None = None) -> Credentials:
    """Load OAuth credentials from GOOGLE_TOKEN_B64 env var or local token.json and refresh."""
    token_file = token_path or (ROOT_DIR / "token.json")
    info = None

    b64 = os.getenv("GOOGLE_TOKEN_B64", "").strip()
    if b64:
        info = json.loads(base64.b64decode(b64).decode("utf-8"))
    elif token_file.exists():
        info = json.loads(token_file.read_text(encoding="utf-8"))
    else:
        raise RuntimeError(
            "Google OAuth token not found. Run `python scripts/setup_auth.py` once "
            "or set GOOGLE_TOKEN_B64 in GitHub Secrets / .env."
        )

    creds = Credentials.from_authorized_user_info(info, scopes=info.get("scopes") or SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        # Persist refreshed token locally if using a file
        if not b64 and token_file.exists():
            token_file.write_text(creds.to_json(), encoding="utf-8")
    return creds
