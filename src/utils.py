import base64
import json
import os
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


def retry_call(fn, retries: int = 3, base_delay: float = 2.0, label: str = "operation"):
    """Retry transient network/API operations with exponential backoff."""
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= retries:
                break
            wait = base_delay * (2 ** (attempt - 1))
            print(f"[retry] {label} failed (attempt {attempt}/{retries}): {str(exc)[:100]} — retrying in {wait:.0f}s")
            time.sleep(wait)
    raise last_exc


def get_tz(name: str = "Asia/Kolkata"):
    """Return ZoneInfo(name), falling back cleanly on Windows without tzdata."""
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == "Asia/Kolkata":
            return timezone(timedelta(hours=5, minutes=30), name="IST")
        return timezone.utc

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
STATE_PATH = ROOT_DIR / "state.json"

load_dotenv(ROOT_DIR / ".env")


def load_config(path: Path = CONFIG_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_state(path: Path = STATE_PATH) -> dict:
    if not path.exists():
        return {
            "processed_videos": {},
            "published_drive_files": {},
            "scheduled_items": [],
            "last_scheduled_utc": None,
            "history": [],
        }
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(state: dict, path: Path = STATE_PATH) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def get_ffmpeg_exe() -> str:
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def slugify(text: str, max_len: int = 48) -> str:
    s = text.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = s.strip("_")
    return (s[:max_len].strip("_")) or "clip"


def parse_bool(val, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes", "y", "on"}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_cookies_file(work_dir: Path) -> Path | None:
    """Materialize YT_COOKIES_B64 env var to a writable cookies.txt, or use local cookies.txt."""
    local = ROOT_DIR / "cookies.txt"
    b64 = os.getenv("YT_COOKIES_B64", "").strip()
    if b64:
        target = work_dir / "cookies.txt"
        raw = base64.b64decode(b64)
        target.write_bytes(raw)
        return target
    if local.exists() and local.stat().st_size > 0:
        # Copy so yt-dlp write-back doesn't dirty repo working tree
        target = work_dir / "cookies.txt"
        shutil.copy2(local, target)
        return target
    return None


def extract_video_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", s)
    if m:
        return m.group(1)
    return slugify(s, 20)
