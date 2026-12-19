"""Encode any local secret file (e.g. cookies.txt or token.json) to base64 for GitHub Secrets."""
import base64
import sys
from pathlib import Path


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/encode_secret.py <path-to-file>")
    src = Path(sys.argv[1])
    if not src.exists():
        raise SystemExit(f"File not found: {src}")
    encoded = base64.b64encode(src.read_bytes()).decode("ascii")
    print(encoded)


if __name__ == "__main__":
    main()
