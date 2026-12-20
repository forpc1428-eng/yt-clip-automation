import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

from .utils import ensure_cookies_file, extract_video_id, get_ffmpeg_exe, retry_call


def _base_ytdlp_cmd(work_dir: Path) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings"]
    if shutil.which("node"):
        cmd += ["--js-runtimes", "node", "--remote-components", "ejs:github"]
    elif shutil.which("deno"):
        cmd += ["--js-runtimes", "deno"]

    cookies = ensure_cookies_file(work_dir)
    if cookies:
        cmd += ["--cookies", str(cookies)]
    else:
        # On cloud/datacenter IPs without cookies, try non-web player clients first
        cmd += ["--extractor-args", "youtube:player_client=tv,android_vr,mweb"]

    proxy = os.getenv("PROXY_URL", "").strip()
    if proxy:
        cmd += ["--proxy", proxy]

    cmd += ["--ffmpeg-location", get_ffmpeg_exe()]
    return cmd


def fetch_latest_channel_videos(channel_id: str, limit: int = 5) -> list[dict]:
    """Poll free YouTube RSS feed (0 API quota!) with automatic retry."""
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    resp = retry_call(
        lambda: requests.get(rss_url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}),
        retries=3, base_delay=2.0, label=f"RSS {channel_id}",
    )
    resp.raise_for_status()

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }
    root = ET.fromstring(resp.text)
    items = []
    for entry in root.findall("atom:entry", ns)[:limit]:
        vid = entry.find("yt:videoId", ns)
        title = entry.find("atom:title", ns)
        published = entry.find("atom:published", ns)
        if vid is None or not vid.text:
            continue
        url = f"https://www.youtube.com/watch?v={vid.text}"
        items.append({
            "video_id": vid.text,
            "title": title.text if title is not None else vid.text,
            "published": published.text if published is not None else "",
            "url": url,
        })
    return items


def _pick_english_audio_format_id(info: dict) -> str | None:
    """Strictly pick the exact English (preferring 'English original') audio format ID."""
    candidates = []
    for f in info.get("formats") or []:
        if f.get("vcodec") != "none" or f.get("acodec", "none") == "none":
            continue
        lang = str(f.get("language") or "").lower().strip()
        note = str(f.get("format_note") or "").lower()
        is_en = lang.startswith("en") or "english" in note
        if not is_en:
            continue
        score = 0.0
        if "original" in note:
            score += 1000.0
        if f.get("ext") == "m4a" or "mp4a" in str(f.get("acodec") or "").lower():
            score += 100.0
        score += float(f.get("abr") or 0.0)
        candidates.append((score, f["format_id"], lang, note))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best = candidates[0]
    print(f"[audio] Selected strict English track: id={best[1]} lang={best[2]} note='{best[3]}'")
    return str(best[1])


def fetch_video_metadata(video_url: str, work_dir: Path) -> dict:
    """Download info.json + English subtitles (json3) without downloading full video."""
    work_dir.mkdir(parents=True, exist_ok=True)
    vid = extract_video_id(video_url)
    info_path = work_dir / f"{vid}.info.json"

    cmd = _base_ytdlp_cmd(work_dir) + [
        "--skip-download",
        "--write-info-json",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs", "en,en-orig",
        "--sub-format", "json3",
        "--sleep-requests", "1",
        "-o", str(work_dir / f"{vid}.%(ext)s"),
        video_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not info_path.exists():
        # Retry without subs if a subtitle 429 interrupted info.json writing
        cmd_info = _base_ytdlp_cmd(work_dir) + [
            "--skip-download",
            "--write-info-json",
            "-o", str(work_dir / f"{vid}.%(ext)s"),
            video_url,
        ]
        res2 = subprocess.run(cmd_info, capture_output=True, text=True)
        if not info_path.exists():
            raise RuntimeError(
                f"yt-dlp metadata failed for {video_url}:\n{res.stderr[-1000:]}\n{res2.stderr[-1000:]}"
            )

    info = json.loads(info_path.read_text(encoding="utf-8"))
    sub_candidates = sorted(work_dir.glob(f"{vid}.en*.json3"))
    sub_path = sub_candidates[0] if sub_candidates else None

    return {
        "video_id": info.get("id", vid),
        "title": info.get("title", vid),
        "upload_date": info.get("upload_date", ""),
        "duration": float(info.get("duration") or 0),
        "channel": info.get("channel") or info.get("uploader") or "",
        "url": video_url,
        "info_path": info_path,
        "sub_path": sub_path,
        "heatmap": info.get("heatmap") or [],
        "chapters": info.get("chapters") or [],
        "en_audio_format_id": _pick_english_audio_format_id(info),
    }


def parse_json3_subtitles(sub_path: Path | None) -> list[dict]:
    """Return deduplicated list of {start, end, text} subtitle entries."""
    if not sub_path or not sub_path.exists():
        return []
    data = json.loads(sub_path.read_text(encoding="utf-8"))
    entries = []
    seen = set()
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        start = float(ev.get("tStartMs", 0)) / 1000.0
        dur = float(ev.get("dDurationMs", 0)) / 1000.0
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ")
        text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        key = (round(start, 1), text)
        if key in seen:
            continue
        seen.add(key)
        entries.append({"start": start, "end": start + max(dur, 1.0), "text": text})
    entries.sort(key=lambda x: x["start"])
    return entries


def download_full_audio(video_url: str, work_dir: Path, video_id: str, audio_format_id: str | None = None) -> Path:
    """Download complete strict-English original audio track."""
    existing = list(work_dir.glob(f"{video_id}.audio.*"))
    if existing and existing[0].stat().st_size > 100_000:
        return existing[0]

    out_tpl = str(work_dir / f"{video_id}.audio.%(ext)s")
    fmt = f"{audio_format_id}/bestaudio[language^=en]" if audio_format_id else "bestaudio[language^=en]/bestaudio[ext=m4a]/bestaudio"
    cmd = _base_ytdlp_cmd(work_dir) + [
        "-f", fmt,
        "--sleep-requests", "1",
        "-o", out_tpl,
        video_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    found = list(work_dir.glob(f"{video_id}.audio.*"))
    if not found:
        raise RuntimeError(f"Audio download failed:\n{res.stderr[-1200:]}")
    return found[0]


def _fmt_hhmmss(seconds: float) -> str:
    s = max(0, int(seconds))
    hh, rem = divmod(s, 3600)
    mm, ss = divmod(rem, 60)
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def parse_json3_words(sub_path: Path | None) -> list[dict]:
    """Extract exact word-level timestamps [{start, end, word}] from YouTube json3 subtitles."""
    if not sub_path or not sub_path.exists():
        return []
    data = json.loads(sub_path.read_text(encoding="utf-8"))
    words: list[dict] = []
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        ev_start = float(ev.get("tStartMs", 0)) / 1000.0
        ev_dur = float(ev.get("dDurationMs", 0)) / 1000.0
        ev_end = ev_start + max(ev_dur, 0.4)

        # Check whether json3 provides per-word tOffsetMs offsets
        has_offsets = any("tOffsetMs" in s for s in segs)
        if has_offsets:
            raw_tokens = []
            for s in segs:
                txt = re.sub(r"[\u200b\u200c\u200d\ufeff\n]+", " ", s.get("utf8", "")).strip()
                if not txt:
                    continue
                t0 = ev_start + float(s.get("tOffsetMs", 0)) / 1000.0
                for piece in txt.split():
                    raw_tokens.append((t0, piece))
            for idx, (t0, piece) in enumerate(raw_tokens):
                t1 = raw_tokens[idx + 1][0] if idx + 1 < len(raw_tokens) else min(ev_end, t0 + 0.55)
                if t1 <= t0:
                    t1 = t0 + 0.18
                words.append({"start": round(t0, 3), "end": round(t1, 3), "word": piece})
        else:
            full_txt = "".join(s.get("utf8", "") for s in segs)
            full_txt = re.sub(r"[\u200b\u200c\u200d\ufeff\n]+", " ", full_txt).strip()
            toks = full_txt.split()
            if not toks:
                continue
            step = max(0.12, (ev_end - ev_start) / len(toks))
            for idx, tok in enumerate(toks):
                t0 = ev_start + idx * step
                words.append({"start": round(t0, 3), "end": round(t0 + step, 3), "word": tok})

    # Deduplicate overlapping auto-caption roll-ups while keeping monotonic order
    words.sort(key=lambda w: (w["start"], w["word"]))
    deduped: list[dict] = []
    for w in words:
        if deduped and abs(w["start"] - deduped[-1]["start"]) < 0.08 and w["word"].lower() == deduped[-1]["word"].lower():
            continue
        if deduped and w["start"] < deduped[-1]["start"] + 0.02:
            continue
        deduped.append(w)
    # Clamp previous word end cleanly so karaoke highlight never overlaps
    for i in range(len(deduped) - 1):
        if deduped[i]["end"] > deduped[i + 1]["start"]:
            deduped[i]["end"] = max(deduped[i]["start"] + 0.05, deduped[i + 1]["start"])
    return deduped


def download_full_video(
    video_url: str,
    out_path: Path,
    work_dir: Path,
    max_height: int = 2160,
    audio_format_id: str | None = None,
    stream_progress: bool = False,
) -> Path:
    """Download highest-bitrate video source paired strictly with English original audio."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and out_path.stat().st_size > 1_000_000:
        return out_path
    a_fmt = audio_format_id or "bestaudio[language^=en]/bestaudio"
    fmt = (
        f"401+{a_fmt}/313+{a_fmt}/bestvideo[height=2160]+{a_fmt}/"
        f"400+{a_fmt}/271+{a_fmt}/bestvideo[height=1440]+{a_fmt}/"
        f"616+{a_fmt}/270+{a_fmt}/614+{a_fmt}/137+{a_fmt}/"
        f"bestvideo[height<={max_height}]+{a_fmt}/best[height<={max_height}]/best"
    )
    cmd = _base_ytdlp_cmd(work_dir) + [
        "-f", fmt,
        "-N", "8",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        video_url,
    ]
    if stream_progress:
        cmd.insert(-1, "--newline")
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        assert proc.stdout is not None
        tail: list[str] = []
        for line in proc.stdout:
            s = line.rstrip("\r\n")
            if s:
                tail.append(s)
                if len(tail) > 25:
                    tail = tail[-25:]
                if "[download]" in s or "[Merger]" in s or "ERROR:" in s:
                    print(s, flush=True)
        rc = proc.wait()
        if rc != 0 or not out_path.exists() or out_path.stat().st_size < 1_000_000:
            raise RuntimeError("Full video download failed:\n" + "\n".join(tail[-10:]))
        return out_path

    res = subprocess.run(cmd, capture_output=True, text=True)
    if not out_path.exists() or out_path.stat().st_size < 1_000_000:
        raise RuntimeError(f"Full video download failed:\n{res.stderr[-1500:]}")
    return out_path


def download_video_section(video_url: str, start_sec: float, end_sec: float, out_path: Path, work_dir: Path) -> Path:
    """Download highest-bitrate padded video section (4K -> 2K -> 1080p Premium 616 -> 270 -> 137)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and out_path.stat().st_size > 100_000:
        return out_path
    section = f"*{_fmt_hhmmss(start_sec)}-{_fmt_hhmmss(end_sec)}"
    cmd = _base_ytdlp_cmd(work_dir) + [
        "-f", "401/313/bestvideo[height=2160]/400/271/bestvideo[height=1440]/616/270/614/137/248/bestvideo",
        "--download-sections", section,
        "--force-keyframes-at-cuts",
        "--sleep-requests", "1",
        "--merge-output-format", "mp4",
        "-o", str(out_path),
        video_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not out_path.exists() or out_path.stat().st_size < 100_000:
        raise RuntimeError(f"Video section download failed ({section}):\n{res.stderr[-1500:]}")
    return out_path
