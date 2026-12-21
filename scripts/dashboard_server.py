"""Zero-dependency local web Control Panel server for yt-clip-automation.

Run:
    python scripts/dashboard_server.py
Then open http://127.0.0.1:8787
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.utils import get_tz, load_config, load_state
from src.youtube_client import compute_next_schedule_slot

DASHBOARD_HTML = ROOT / "dashboard" / "index.html"
PORT = int(os.getenv("DASHBOARD_PORT", "8787"))

_job_lock = threading.Lock()
_job_state = {
    "running": False, "stage": "Idle", "command": "", "exit_code": None, "logs": [],
    "progress": {"pct": 0.0, "speed": "", "eta": "", "label": ""},
    "dl_progress": {"pct": 0.0, "speed": "", "eta": "", "label": ""},
    "ul_progress": {"pct": 0.0, "speed": "", "eta": "", "label": ""},
}
_active_proc: subprocess.Popen | None = None

_DL_PROG_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%.*?at\s+(\S+)\s+ETA\s+(\S+)")
_UL_PROG_RE = re.compile(r"\[upload-progress\]\s+pct=(\d+(?:\.\d+)?)\s+speed=(\S+)\s+eta=(\S+)\s+label=(.+)$")
_CLIP_PROG_RE = re.compile(r"\[clip-progress\]\s+done=(\d+/\d+)\s+pct=(\d+(?:\.\d+)?)\s+eta=(.+)$")


def _infer_stage(line: str) -> str | None:
    low = line.lower()
    if "[download-inbox" in low or "[local-batch" in low or "[cache-drive" in low:
        return line.strip()
    if "=== round" in low or "=== local round" in low or "=== cloud round" in low or "[batch" in low or "[cloud " in low:
        return line.strip()
    if "[1/6]" in low:
        return "Fetching video metadata..."
    if "[2/6]" in low:
        return "Checking / fetching transcript..."
    if "[3/6]" in low:
        return "Picking viral moments with Gemini AI..."
    if "downloading full" in low:
        return "Downloading full source video & saving to Drive first..."
    if "reusing cached source" in low:
        return "Loading cached source video from Drive..."
    if "cached source saved" in low:
        return "Source saved to Drive! Starting edit..."
    if "[4/6]" in low or "[4/5]" in low or "rendering" in low:
        return "Editing & rendering 1:1 square Short..."
    if "[5/6]" in low or "syncing all clips to google drive" in low:
        return "Uploading finished Shorts to Google Drive..."
    if "[6/6]" in low or "scheduling" in low:
        return "Scheduling Short on YouTube..."
    if "[done]" in low:
        return "Finished"
    if "[stopped]" in low:
        return "Stopped by user"
    return None


def _append_log(line: str) -> None:
    clean = line.rstrip("\r\n")
    stage = _infer_stage(clean)
    dl_m = _DL_PROG_RE.search(clean)
    ul_m = _UL_PROG_RE.search(clean)
    clip_m = _CLIP_PROG_RE.search(clean)
    with _job_lock:
        if stage:
            _job_state["stage"] = stage
        if dl_m:
            _job_state["dl_progress"] = {
                "pct": float(dl_m.group(1)),
                "speed": dl_m.group(2),
                "eta": dl_m.group(3),
                "label": _job_state["stage"],
            }
            _job_state["progress"] = _job_state["dl_progress"]
        elif ul_m:
            _job_state["ul_progress"] = {
                "pct": float(ul_m.group(1)),
                "speed": ul_m.group(2),
                "eta": ul_m.group(3),
                "label": ul_m.group(4).strip(),
            }
            if float(ul_m.group(1)) >= 100.0:
                _invalidate_drive_cache()
        elif "[upload] synced " in clean.lower():
            _invalidate_drive_cache()
        elif clip_m:
            _job_state["dl_progress"] = {
                "pct": float(clip_m.group(2)),
                "speed": f"{clip_m.group(1)} done",
                "eta": clip_m.group(3).strip(),
                "label": _job_state["stage"],
            }
            _job_state["progress"] = _job_state["dl_progress"]
        _job_state["logs"].append(clean)
        if len(_job_state["logs"]) > 250:
            _job_state["logs"] = _job_state["logs"][-250:]


def _run_local_pipeline(args: list[str], post_dispatch: list[str] | None = None) -> None:
    global _active_proc
    with _job_lock:
        _job_state["running"] = True
        _job_state["stage"] = "Starting..."
        _job_state["exit_code"] = None
        _job_state["command"] = " ".join(args)
        _job_state["progress"] = {"pct": 0.0, "speed": "", "eta": "estimating...", "label": "Starting..."}
        _job_state["dl_progress"] = {"pct": 0.0, "speed": "", "eta": "", "label": ""}
        _job_state["ul_progress"] = {"pct": 0.0, "speed": "", "eta": "", "label": ""}
        _job_state["logs"] = [f"$ {' '.join(args)}"]
    try:
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        with _job_lock:
            _active_proc = proc
        assert proc.stdout is not None
        for line in proc.stdout:
            _append_log(line)
        rc = proc.wait()
        if rc == 0 and post_dispatch:
            _append_log("[cloud] All sources cached in Drive! Triggering GitHub Cloud batch...")
            res = subprocess.run(post_dispatch, cwd=str(ROOT), capture_output=True, text=True)
            if res.returncode == 0:
                _append_log(f"[cloud] Triggered GitHub Actions cloud-batch! {res.stdout.strip()}")
                with _job_lock:
                    _job_state["stage"] = "Sources saved to Drive & Cloud Editing Started!"
            else:
                _append_log(f"[cloud error] {res.stderr.strip() or res.stdout.strip()}")
                rc = res.returncode
        with _job_lock:
            _job_state["exit_code"] = rc
            if rc != 0:
                _job_state["stage"] = f"Exited ({rc})"
            elif not post_dispatch:
                _job_state["stage"] = "Finished"
            _job_state["logs"].append(f"[done] exit code = {rc}")
    except Exception as exc:
        with _job_lock:
            _job_state["exit_code"] = -1
            _job_state["stage"] = f"Error: {exc}"
            _job_state["logs"].append(f"[error] {exc}")
    finally:
        with _job_lock:
            _active_proc = None
            _job_state["running"] = False


def _next_slots_preview(cfg: dict, state: dict, n: int = 9) -> list[str]:
    tz = get_tz(cfg["schedule"].get("timezone", "Asia/Kolkata"))
    temp = {"last_scheduled_utc": state.get("last_scheduled_utc")}
    out = []
    for _ in range(n):
        dt = compute_next_schedule_slot(temp, cfg)
        temp["last_scheduled_utc"] = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        out.append(dt.astimezone(tz).strftime("%a %d %b · %I:%M %p %Z"))
    return out


_drive_cache_lock = threading.Lock()
_drive_cache = {"ts": 0.0, "names": set(), "folders": [], "source_files": []}


def _invalidate_drive_cache() -> None:
    with _drive_cache_lock:
        _drive_cache["ts"] = 0.0


def _get_drive_cached_info() -> dict:
    if not os.getenv("DRIVE_FOLDER_ID", "").strip():
        return {"names": set(), "folders": [], "source_files": []}
    now = time.time()
    with _drive_cache_lock:
        if now - _drive_cache["ts"] < 15.0 and _drive_cache["folders"]:
            return {
                "names": set(_drive_cache["names"]),
                "folders": list(_drive_cache["folders"]),
                "source_files": list(_drive_cache["source_files"]),
            }
    try:
        from src.drive_client import DriveClient
        cfg = load_config()
        drv = DriveClient()
        root_id = drv.root_folder_id
        dcfg = cfg.get("drive", {})
        folder_specs = [
            ("Root", root_id),
            (dcfg.get("sources_subfolder", "03_Source_Cache"), drv.ensure_subfolder(dcfg.get("sources_subfolder", "03_Source_Cache"))),
            (dcfg.get("ready_subfolder", "01_Ready_To_Post"), drv.ensure_subfolder(dcfg.get("ready_subfolder", "01_Ready_To_Post"))),
            (dcfg.get("posted_subfolder", "02_Published_Shorts"), drv.ensure_subfolder(dcfg.get("posted_subfolder", "02_Published_Shorts"))),
            (dcfg.get("batches_subfolder", "05_Batches"), drv.ensure_subfolder(dcfg.get("batches_subfolder", "05_Batches"))),
        ]
        folders = [{"name": n, "id": fid, "url": drv.get_folder_link(fid)} for n, fid in folder_specs]
        sid = folder_specs[1][1]
        raw_files = drv.list_files(sid)
        names = {f["name"] for f in raw_files}
        source_files = [
            {
                "id": f["id"],
                "name": f["name"],
                "size_mb": round(int(f.get("size") or 0) / (1024 * 1024), 1),
                "url": f"https://drive.google.com/file/d/{f['id']}/view",
            }
            for f in raw_files if f["name"].endswith(".mp4")
        ]
        with _drive_cache_lock:
            _drive_cache["ts"] = now
            _drive_cache["names"] = names
            _drive_cache["folders"] = folders
            _drive_cache["source_files"] = source_files
        return {"names": names, "folders": folders, "source_files": source_files}
    except Exception:
        with _drive_cache_lock:
            return {
                "names": set(_drive_cache["names"]),
                "folders": list(_drive_cache["folders"]),
                "source_files": list(_drive_cache["source_files"]),
            }


def _status_payload() -> dict:
    cfg = load_config()
    state = load_state()
    checks = {
        "credentials_json": (ROOT / "credentials.json").exists(),
        "google_token": bool(os.getenv("GOOGLE_TOKEN_B64", "").strip()) or (ROOT / "token.json").exists(),
        "drive_folder_id": bool(os.getenv("DRIVE_FOLDER_ID", "").strip()),
        "gemini_api_key": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "yt_cookies": bool(os.getenv("YT_COOKIES_B64", "").strip()) or (ROOT / "cookies.txt").exists(),
        "github_repo": bool(os.getenv("GITHUB_REPO", "").strip()),
        "telegram": bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip() and os.getenv("TELEGRAM_CHAT_ID", "").strip()),
    }
    with _job_lock:
        job = dict(_job_state)
    local_videos = []
    for search_dir in (ROOT / "inbox", Path.home() / "Desktop", Path.home() / "Downloads"):
        if search_dir.exists():
            for ext in ("*.mp4", "*.mov", "*.mkv", "*.webm"):
                for p in sorted(search_dir.glob(ext)):
                    local_videos.append(str(p))
    s_file = ROOT / "work" / "upload_sessions.json"
    partial_map = {}
    if s_file.exists():
        try:
            partial_map = json.loads(s_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    partial_uls = len(partial_map)
    drive_info = _get_drive_cached_info()
    drive_names = drive_info["names"]
    active_ul_label = str((job.get("ul_progress") or {}).get("label") or "")

    inbox_dir = ROOT / "inbox"
    inbox_files = []
    clip_ranges = state.get("video_clip_ranges", {})
    if inbox_dir.exists():
        for ext in ("*.mp4", "*.mov", "*.mkv", "*.webm"):
            for p in sorted(inbox_dir.glob(ext)):
                m = re.search(r"\[([A-Za-z0-9_-]{6,15})\]", p.name)
                vid = m.group(1) if m else f"local_{p.stem[:24]}"
                drv_mp4 = f"{vid}.mp4"
                if job.get("running") and drv_mp4 in active_ul_label and not active_ul_label.endswith("(already in Drive)"):
                    d_status = "Uploading..."
                elif drv_mp4 in drive_names:
                    d_status = "In Drive"
                elif drv_mp4 in partial_map:
                    d_status = "Paused"
                else:
                    d_status = "Local"
                inbox_files.append({
                    "name": p.name,
                    "path": str(p),
                    "size_mb": round(p.stat().st_size / (1024 * 1024), 1),
                    "video_id": vid,
                    "clips_made": len(clip_ranges.get(vid, [])),
                    "drive_status": d_status,
                })
    rem_urls = 0
    q_file = ROOT / "work" / "download_queue.json"
    if q_file.exists():
        try:
            qd = json.loads(q_file.read_text(encoding="utf-8"))
            done_set = set(qd.get("completed_urls") or [])
            rem_urls = len([u for u in (qd.get("urls") or []) if u not in done_set])
        except Exception:
            pass
    return {
        "config": cfg,
        "state": state,
        "checks": checks,
        "next_slots": _next_slots_preview(cfg, state, 9),
        "local_videos": local_videos[:40],
        "inbox_files": inbox_files,
        "drive_info": {"folders": drive_info["folders"], "source_files": drive_info["source_files"]},
        "resume_pending": {"remaining": rem_urls, "partial_uploads": partial_uls},
        "job": job,
    }


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, obj: dict, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict:
        ln = int(self.headers.get("Content-Length") or 0)
        if ln <= 0:
            return {}
        return json.loads(self.rfile.read(ln).decode("utf-8"))

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            html = DASHBOARD_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return
        if self.path == "/api/status":
            self._send_json(_status_payload())
            return
        self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        try:
            body = self._read_body()
        except Exception as exc:
            self._send_json({"error": f"Invalid JSON: {exc}"}, 400)
            return

        if self.path == "/api/secrets":
            # Save allowed secret keys safely to local .env AND GitHub Secrets via gh CLI
            allowed = {"GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "PROXY_URL", "DRIVE_FOLDER_ID"}
            repo = os.getenv("GITHUB_REPO", "forpc1428-eng/yt-clip-automation").strip()
            saved_env = []
            saved_gh = []
            errors = []
            env_path = ROOT / ".env"
            lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
            for k, v in body.items():
                key = str(k).strip().upper()
                val = str(v or "").strip()
                if key not in allowed or not val:
                    continue
                # Update .env line in place or append
                updated = False
                for idx, ln in enumerate(lines):
                    if ln.startswith(f"{key}="):
                        lines[idx] = f"{key}={val}"
                        updated = True
                        break
                if not updated:
                    lines.append(f"{key}={val}")
                os.environ[key] = val
                saved_env.append(key)
                if repo:
                    res = subprocess.run(
                        ["gh", "secret", "set", key, "--repo", repo],
                        input=val, text=True, capture_output=True,
                    )
                    if res.returncode == 0:
                        saved_gh.append(key)
                    else:
                        errors.append(f"{key}: {res.stderr.strip()}")
            env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self._send_json({"ok": not errors, "saved_env": saved_env, "saved_gh": saved_gh, "errors": errors})
            return

        if self.path == "/api/config":
            cfg_path = ROOT / "config.json"
            cfg_path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            self._send_json({"ok": True})
            return

        if self.path == "/api/run":
            with _job_lock:
                if _job_state["running"]:
                    self._send_json({"error": "A job is already running"}, 409)
                    return

            local_file = str(body.get("local_file") or "").strip()
            raw_urls = [ln.strip() for ln in str(body.get("video_url") or "").splitlines() if ln.strip()]
            round_robin = bool(body.get("round_robin", True))
            cmd = [sys.executable, "-u", "-m", "src.pipeline"]
            if local_file:
                cmd += ["--mode", "local", "--local-file", local_file, "--count", str(int(body.get("num_clips") or 1))]
            elif len(raw_urls) > 1 or (len(raw_urls) == 1 and round_robin and int(body.get("num_clips") or 1) > 1):
                batch_file = ROOT / "work" / "batch_urls.txt"
                batch_file.parent.mkdir(parents=True, exist_ok=True)
                batch_file.write_text("\n".join(raw_urls) + "\n", encoding="utf-8")
                cmd += ["--mode", "batch", "--urls-file", str(batch_file), "--total-clips", str(int(body.get("num_clips") or len(raw_urls)))]
            elif len(raw_urls) == 1:
                cmd += ["--mode", "url", "--url", raw_urls[0], "--count", str(int(body.get("num_clips") or 1))]
            else:
                cmd += ["--mode", "auto", "--count", str(int(body.get("num_clips") or 1))]
            if body.get("drive_ready"):
                cmd.append("--drive-ready")
            cmd += [
                "--min-sec", str(float(body.get("min_sec") or 30)),
                "--max-sec", str(float(body.get("max_sec") or 58)),
                "--drive", "true" if body.get("drive_upload", True) else "false",
                "--schedule", "true" if body.get("yt_schedule", False) else "false",
                "--captions", "true" if body.get("captions", True) else "false",
                "--hook", "true" if body.get("hook", True) else "false",
                "--posts-per-day", str(int(body.get("posts_per_day") or 3)),
            ]
            if body.get("force"):
                cmd.append("--force")

            threading.Thread(target=_run_local_pipeline, args=(cmd,), daemon=True).start()
            self._send_json({"ok": True, "command": " ".join(cmd)})
            return

        if self.path == "/api/stop":
            with _job_lock:
                proc = _active_proc
                was_running = _job_state["running"]
                _job_state["running"] = False
                _job_state["stage"] = "Stopped by user"
                _job_state["logs"].append("[stopped] Job cancelled by user.")
            if proc is not None and proc.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                    else:
                        proc.terminate()
                except Exception:
                    pass
            self._send_json({"ok": True, "was_running": was_running})
            return

        if self.path == "/api/download":
            with _job_lock:
                if _job_state["running"]:
                    self._send_json({"error": "A job is already running"}, 409)
                    return
            raw_urls = [ln.strip() for ln in str(body.get("video_url") or "").splitlines() if ln.strip()]
            if not raw_urls:
                self._send_json({"error": "Paste at least 1 YouTube URL to download"}, 400)
                return
            batch_file = ROOT / "work" / "batch_urls.txt"
            batch_file.parent.mkdir(parents=True, exist_ok=True)
            batch_file.write_text("\n".join(raw_urls) + "\n", encoding="utf-8")
            max_h = int(body.get("max_height") or 1440)
            cmd = [
                sys.executable, "-u", "-m", "src.pipeline",
                "--mode", "download-inbox",
                "--urls-file", str(batch_file),
                "--max-height", str(max_h),
            ]
            threading.Thread(target=_run_local_pipeline, args=(cmd,), daemon=True).start()
            self._send_json({"ok": True, "count": len(raw_urls)})
            return

        if self.path == "/api/resume_download":
            with _job_lock:
                if _job_state["running"]:
                    self._send_json({"error": "A job is already running"}, 409)
                    return
            q_file = ROOT / "work" / "download_queue.json"
            batch_file = ROOT / "work" / "batch_urls.txt"
            if q_file.exists():
                qd = json.loads(q_file.read_text(encoding="utf-8"))
                urls = qd.get("urls") or []
                if urls:
                    batch_file.write_text("\n".join(urls) + "\n", encoding="utf-8")
            if not batch_file.exists():
                self._send_json({"error": "No previous download queue found"}, 404)
                return
            max_h = int(body.get("max_height") or 1440)
            cmd = [
                sys.executable, "-u", "-m", "src.pipeline",
                "--mode", "download-inbox",
                "--urls-file", str(batch_file),
                "--max-height", str(max_h),
            ]
            threading.Thread(target=_run_local_pipeline, args=(cmd,), daemon=True).start()
            self._send_json({"ok": True})
            return

        if self.path == "/api/make_shorts":
            with _job_lock:
                if _job_state["running"]:
                    self._send_json({"error": "A job is already running"}, 409)
                    return
            selected = [str(p).strip() for p in (body.get("selected_files") or []) if str(p).strip()]
            cmd = [sys.executable, "-u", "-m", "src.pipeline", "--mode", "local-batch"]
            if selected:
                files_file = ROOT / "work" / "selected_files.txt"
                files_file.parent.mkdir(parents=True, exist_ok=True)
                files_file.write_text("\n".join(selected) + "\n", encoding="utf-8")
                cmd += ["--files-file", str(files_file)]
            cmd += [
                "--total-clips", str(int(body.get("num_clips") or 20)),
                "--min-sec", str(float(body.get("min_sec") or 30)),
                "--max-sec", str(float(body.get("max_sec") or 58)),
                "--drive", "true" if body.get("drive_upload", True) else "false",
                "--schedule", "true" if body.get("yt_schedule", False) else "false",
                "--captions", "true" if body.get("captions", True) else "false",
                "--hook", "true" if body.get("hook", True) else "false",
                "--posts-per-day", str(int(body.get("posts_per_day") or 3)),
            ]
            if body.get("drive_ready"):
                cmd.append("--drive-ready")
            threading.Thread(target=_run_local_pipeline, args=(cmd,), daemon=True).start()
            self._send_json({"ok": True})
            return

        if self.path == "/api/open_folder":
            which = str(body.get("folder") or "inbox").strip()
            target = ROOT / ("output" if which == "output" else "inbox")
            target.mkdir(parents=True, exist_ok=True)
            if os.name == "nt":
                os.startfile(str(target))
            self._send_json({"ok": True, "path": str(target)})
            return

        if self.path == "/api/delete_inbox":
            target = Path(str(body.get("path") or "")).resolve()
            inbox_root = (ROOT / "inbox").resolve()
            if target.parent == inbox_root and target.exists():
                target.unlink()
                self._send_json({"ok": True})
            else:
                self._send_json({"error": "Invalid file"}, 400)
            return

        if self.path == "/api/cache_and_cloud":
            with _job_lock:
                if _job_state["running"]:
                    self._send_json({"error": "A job is already running"}, 409)
                    return
            repo = os.getenv("GITHUB_REPO", "").strip()
            wf = os.getenv("GITHUB_WORKFLOW_FILE", "auto_clip_and_schedule.yml").strip()
            if not repo:
                self._send_json({"error": "Set GITHUB_REPO in .env first (e.g. username/yt-clip-automation)"}, 400)
                return
            raw_urls = [ln.strip() for ln in str(body.get("video_url") or "").splitlines() if ln.strip()]
            if not raw_urls:
                self._send_json({"error": "Paste at least 1 YouTube URL first"}, 400)
                return
            batch_file = ROOT / "work" / "batch_urls.txt"
            batch_file.parent.mkdir(parents=True, exist_ok=True)
            batch_file.write_text("\n".join(raw_urls) + "\n", encoding="utf-8")
            cache_cmd = [
                sys.executable, "-u", "-m", "src.pipeline",
                "--mode", "cache-drive",
                "--urls-file", str(batch_file),
                "--trigger-cloud",
                "--total-clips", str(int(body.get("num_clips") or 30)),
                "--min-sec", str(float(body.get("min_sec") or 30)),
                "--max-sec", str(float(body.get("max_sec") or 58)),
                "--schedule", "true" if body.get("yt_schedule", True) else "false",
                "--captions", "true" if body.get("captions", True) else "false",
                "--hook", "true" if body.get("hook", True) else "false",
                "--posts-per-day", str(int(body.get("posts_per_day") or 3)),
            ]
            threading.Thread(target=_run_local_pipeline, args=(cache_cmd,), daemon=True).start()
            self._send_json({"ok": True, "count": len(raw_urls)})
            return

        if self.path == "/api/dispatch":
            repo = os.getenv("GITHUB_REPO", "").strip()
            wf = os.getenv("GITHUB_WORKFLOW_FILE", "auto_clip_and_schedule.yml").strip()
            if not repo:
                self._send_json({"error": "Set GITHUB_REPO in .env first (e.g. username/yt-clip-automation)"}, 400)
                return

            raw_url_str = str(body.get("video_url") or "").strip()
            if body.get("cloud_from_drive"):
                gh_mode = "cloud-batch"
                raw_url_str = str(body.get("source_filter") or "").strip()
            else:
                gh_mode = "url" if raw_url_str else "cloud-batch"
            gh_args = [
                "gh", "workflow", "run", wf, "--repo", repo,
                "-f", f"mode={gh_mode}",
                "-f", f"video_url={raw_url_str}",
                "-f", f"num_clips={int(body.get('num_clips') or 30)}",
                "-f", f"min_sec={body.get('min_sec') or 30}",
                "-f", f"max_sec={body.get('max_sec') or 58}",
                "-f", f"drive_upload={'true' if body.get('drive_upload', True) else 'false'}",
                "-f", f"yt_schedule={'true' if body.get('yt_schedule', True) else 'false'}",
                "-f", f"captions={'true' if body.get('captions', True) else 'false'}",
                "-f", f"hook_overlay={'true' if body.get('hook', True) else 'false'}",
                "-f", f"posts_per_day={int(body.get('posts_per_day') or 3)}",
                "-f", f"force={'true' if body.get('force') else 'false'}",
            ]
            res = subprocess.run(gh_args, capture_output=True, text=True)
            if res.returncode != 0:
                self._send_json({"error": res.stderr or res.stdout or "gh workflow run failed"}, 500)
                return
            self._send_json({"ok": True, "output": res.stdout.strip() or "Dispatched to GitHub Actions!"})
            return

        self._send_json({"error": "Not found"}, 404)

    def log_message(self, format: str, *args) -> None:
        return


def main() -> None:
    url = f"http://127.0.0.1:{PORT}"
    print(f"Control Panel running at {url}")
    if os.getenv("NO_BROWSER", "") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    ThreadingHTTPServer.allow_reuse_address = os.name != "nt"
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
