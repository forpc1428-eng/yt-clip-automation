import argparse
import json
import os
import shutil
from pathlib import Path

from .captions import build_premium_ass
from .clipper import render_smart_short
from .downloader import (
    download_full_audio,
    download_full_video,
    download_video_section,
    fetch_latest_channel_videos,
    fetch_video_metadata,
    parse_json3_subtitles,
    parse_json3_words,
)
from .drive_client import DriveClient
from .notify import send_telegram
from .picker import select_best_clips
from .utils import (
    ROOT_DIR,
    extract_video_id,
    get_ffmpeg_exe,
    get_tz,
    load_config,
    load_state,
    parse_bool,
    save_state,
    slugify,
    utc_now,
)
from .youtube_client import YouTubeClient, compute_next_schedule_slot


def _process_video(
    video_url: str,
    cfg: dict,
    state: dict,
    count: int,
    min_sec: float | None,
    max_sec: float | None,
    do_drive: bool,
    do_schedule: bool,
    posts_per_day: int | None,
    captions_on: bool,
    hook_on: bool,
    force: bool,
    output_dir: Path,
    work_dir: Path,
    drive_mode_ready: bool = False,
    preloaded_meta: dict | None = None,
) -> dict:
    vid = extract_video_id(video_url)
    if not force and vid in state.get("processed_videos", {}):
        print(f"[skip] Already processed video {vid}")
        return {"skipped": True, "video_id": vid}

    vid_work = work_dir / vid
    vid_work.mkdir(parents=True, exist_ok=True)

    if preloaded_meta is not None:
        print(f"[1/6] Reusing probed metadata & subtitles for {preloaded_meta['title']}")
        meta = preloaded_meta
    else:
        print(f"[1/6] Fetching metadata & word-level subtitles for {video_url}")
        meta = fetch_video_metadata(video_url, vid_work)
    entries = parse_json3_subtitles(meta.get("sub_path"))
    words = parse_json3_words(meta.get("sub_path"))

    print(f"[2/6] Downloading strict-English audio track ({meta['title']})")
    audio_path = download_full_audio(video_url, vid_work, meta["video_id"], audio_format_id=meta.get("en_audio_format_id"))

    print(f"[3/6] Picking top {count} high-retention Shorts moments (30-58s)...")
    prev_ranges = [(float(r[0]), float(r[1])) for r in state.get("video_clip_ranges", {}).get(meta["video_id"], [])]
    picked, picker_used = select_best_clips(
        meta, entries, audio_path, cfg, count=count, min_sec=min_sec, max_sec=max_sec,
        excluded_ranges=prev_ranges,
    )
    if not picked:
        raise RuntimeError(f"No valid clips selected for {video_url}")
    print(f"      Selected {len(picked)} clip(s) via [{picker_used}]")

    date_tag = meta.get("upload_date") or utc_now().strftime("%Y%m%d")
    if len(date_tag) == 8:
        date_tag = f"{date_tag[:4]}-{date_tag[4:6]}-{date_tag[6:8]}"
    batch_name = f"{date_tag}_{slugify(meta['title'], 32)}"
    batch_out = output_dir / batch_name
    batch_out.mkdir(parents=True, exist_ok=True)

    target_w = int(cfg["clips"].get("target_width", 1440))
    target_h = int(cfg["clips"].get("target_height", 1440))

    # Check/populate optional Google Drive `sources/` cache so a video is downloaded ONCE & reused forever
    cached_full_src = None
    drv_cache_client = None
    cache_enabled = bool(cfg.get("drive", {}).get("cache_source_in_drive", True)) and do_drive and bool(os.getenv("DRIVE_FOLDER_ID", "").strip())
    if cache_enabled:
        try:
            drv_cache_client = DriveClient()
            sources_id = drv_cache_client.ensure_subfolder(cfg["drive"].get("sources_subfolder", "sources"))
            cache_name = f"{meta['video_id']}.mp4"
            local_full = vid_work / cache_name
            found_cached = drv_cache_client.find_file_by_name(cache_name, sources_id)
            if found_cached:
                print(f"      Reusing cached source from Drive/sources/{cache_name} (zero YouTube download!)")
                drv_cache_client.download_file(found_cached["id"], local_full)
                cached_full_src = local_full
            else:
                max_h = int(cfg["drive"].get("source_max_height", 1440))
                print(f"      Downloading full {max_h}p source once & caching to Drive/sources/{cache_name}...")
                download_full_video(video_url, local_full, vid_work, max_height=max_h, audio_format_id=meta.get("en_audio_format_id"))
                drv_cache_client.upload_file(local_full, sources_id, mime_type="video/mp4")
                keep_n = int(cfg["drive"].get("max_cached_sources", 5))
                drv_cache_client.prune_oldest_files(sources_id, keep_newest=keep_n)
                cached_full_src = local_full
                print(f"      Cached source saved to Drive/sources/{cache_name}")
        except Exception as exc:
            print(f"      [warn] Source cache skipped ({exc}); falling back to fast segment download.")
            cached_full_src = None

    print(f"[4/6] Rendering strict {target_w}x{target_h} Shorts...")
    rendered_clips = []
    for idx, c in enumerate(picked, start=1):
        out_name = f"{idx:02d}_{c['slug']}.mp4"
        out_path = batch_out / out_name

        if cached_full_src is not None:
            raw_path = cached_full_src
            local_start = c["start"]
            local_end = c["end"]
        else:
            pad = 3.0
            dl_start = max(0.0, c["start"] - pad)
            dl_end = min(meta["duration"], c["end"] + pad) if meta["duration"] > 0 else c["end"] + pad
            raw_path = vid_work / f"raw_{idx:02d}.mp4"
            download_video_section(video_url, dl_start, dl_end, raw_path, vid_work)
            local_start = c["start"] - dl_start
            local_end = local_start + (c["end"] - c["start"])

        # Generate sleek editorial ASS captions + 3s visual hook bar
        ass_path = None
        if captions_on or hook_on:
            ass_file = vid_work / f"clip_{idx:02d}.ass"
            ass_path = build_premium_ass(
                out_ass_path=ass_file,
                words=words,
                clip_start=c["start"],
                clip_end=c["end"],
                cfg=cfg,
                hook_text=c.get("hook_text", ""),
                play_res_x=target_w,
                play_res_y=target_h,
                captions_enabled=captions_on,
                hook_enabled=hook_on,
            )

        render_info = render_smart_short(
            video_src=raw_path,
            out_path=out_path,
            start_sec=local_start,
            end_sec=local_end,
            cfg=cfg,
            audio_src=audio_path,
            audio_start_sec=c["start"],
            ass_path=ass_path,
        )
        print(
            f"      Rendered {out_name} ({render_info['duration']}s, {render_info['width']}x{render_info['height']}, "
            f"{render_info['size_mb']} MB, captions={render_info['captions_burned']})"
        )
        rendered_clips.append({**c, **render_info, "filename": out_name, "source_url": video_url})

    # STEP 5: STRICT DRIVE-FIRST SYNC (sync ALL clips to Drive BEFORE touching YouTube!)
    print("[5/6] Syncing ALL clips to Google Drive first...")
    drive_folder_link = None
    drive_client = None
    target_folder_id = None
    strict_drive_first = bool(cfg.get("drive", {}).get("strict_drive_first", True))

    if do_drive:
        if os.getenv("DRIVE_FOLDER_ID", "").strip():
            drive_client = DriveClient()
            if drive_mode_ready:
                target_folder_id = drive_client.ensure_subfolder(cfg["drive"].get("ready_subfolder", "01_Ready_To_Post"))
            else:
                batches_id = drive_client.ensure_subfolder(cfg["drive"].get("batches_subfolder", "05_Batches"))
                target_folder_id = drive_client.ensure_subfolder(batch_name, parent_id=batches_id)
            drive_folder_link = drive_client.get_folder_link(target_folder_id)

            for clip in rendered_clips:
                clip_path = Path(clip["file"])
                drv_res = drive_client.upload_file(clip_path, target_folder_id, mime_type="video/mp4")
                if not drv_res.get("id"):
                    raise RuntimeError(f"Drive upload did not return file ID for {clip_path.name}")
                clip["drive"] = drv_res
                print(f"      Drive synced: {drv_res.get('name')} ({drv_res.get('id')})")
        else:
            print("      [warn] DRIVE_FOLDER_ID not set — Drive sync skipped (saved locally).")
            if strict_drive_first and do_schedule:
                print("      [info] strict_drive_first is on, skipping YouTube until Drive is configured.")
                do_schedule = False

    # STEP 6: Schedule to YouTube Shorts (only AFTER Drive sync completes!)
    print("[6/6] Scheduling clips on YouTube Shorts...")
    yt_client = None
    tz = get_tz(cfg["schedule"].get("timezone", "Asia/Kolkata"))
    if do_schedule:
        if os.getenv("GOOGLE_TOKEN_B64", "").strip() or (ROOT_DIR / "token.json").exists():
            yt_client = YouTubeClient()
        else:
            print("      [warn] Google OAuth token missing — skipping YouTube schedule.")

    auto_cat = bool(cfg["youtube"].get("auto_category", True))
    for clip in rendered_clips:
        clip_path = Path(clip["file"])
        sidecar = {
            "title": clip["title"],
            "description": clip["description"],
            "tags": clip["tags"],
            "hashtags": clip.get("hashtags") or [],
            "category_id": clip.get("category_id") if auto_cat else str(cfg["youtube"].get("category_id", "24")),
            "hook_text": clip.get("hook_text", ""),
            "hook_score": clip.get("hook_score"),
            "source_url": video_url,
            "source_title": meta["title"],
            "start": clip["start"],
            "end": clip["end"],
            "duration": clip["duration"],
            "resolution": f"{clip['width']}x{clip['height']}",
            "picker": picker_used,
            "drive": clip.get("drive"),
        }

        if yt_client is not None:
            clip_key = f"{meta['video_id']}:{clip['start']:.0f}-{clip['end']:.0f}"
            uploaded_keys = state.setdefault("uploaded_clip_keys", {})
            if not force and clip_key in uploaded_keys:
                print(f"      [skip] Clip {clip_key} already uploaded -> {uploaded_keys[clip_key]}")
                continue
            slot_utc = compute_next_schedule_slot(state, cfg, posts_per_day_override=posts_per_day)
            try:
                yt_res = yt_client.upload_scheduled_short(
                    video_path=clip_path,
                    title=clip["title"],
                    description=clip["description"],
                    tags=clip["tags"],
                    publish_at_utc=slot_utc,
                    cfg=cfg,
                    source_url=video_url,
                    category_id=sidecar["category_id"],
                    hashtags=clip.get("hashtags") or [],
                )
                state["last_scheduled_utc"] = slot_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                uploaded_keys[clip_key] = yt_res["url"]
                state.setdefault("scheduled_items", []).append({
                    "video_id": yt_res["video_id"],
                    "title": yt_res["title"],
                    "url": yt_res["url"],
                    "publish_at_utc": yt_res["publish_at_utc"],
                    "source_id": meta["video_id"],
                })
                state["scheduled_items"] = state["scheduled_items"][-200:]
                save_state(state)
                local_slot = slot_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
                clip["youtube"] = {**yt_res, "publish_at_local": local_slot}
                sidecar["youtube"] = clip["youtube"]
                print(f"      Scheduled YT: {yt_res['url']} (cat={sidecar['category_id']}) @ {local_slot}")
            except Exception as exc:
                if "uploadLimitExceeded" in str(exc) and drive_client is not None:
                    print("      [warn] YouTube channel daily uploadLimitExceeded — saving clip to Drive/01_Ready_To_Post/ for automatic 3/day queue!")
                    ready_id = drive_client.ensure_subfolder(cfg["drive"].get("ready_subfolder", "01_Ready_To_Post"))
                    drive_client.upload_file(clip_path, ready_id, mime_type="video/mp4")
                    sc_path = clip_path.with_suffix(".json")
                    sc_path.write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
                    drive_client.upload_file(sc_path, ready_id, mime_type="application/json")
                    yt_client = None  # Stop further YT attempts this run; remaining clips queue to Drive
                else:
                    raise

        if drive_client is not None and drive_mode_ready and target_folder_id:
            sc_path = clip_path.with_suffix(".json")
            sc_path.write_text(json.dumps(sidecar, indent=2, ensure_ascii=False), encoding="utf-8")
            drive_client.upload_file(sc_path, target_folder_id, mime_type="application/json")

    manifest = {
        "video_id": meta["video_id"],
        "source_title": meta["title"],
        "source_url": video_url,
        "picker": picker_used,
        "processed_at_utc": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "drive_folder": drive_folder_link,
        "clips": rendered_clips,
    }
    manifest_path = batch_out / "metadata.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    if drive_client is not None and not drive_mode_ready and target_folder_id:
        drive_client.upload_file(manifest_path, target_folder_id, mime_type="application/json")

    # Record clipped ranges so round-robin repeat passes never duplicate timestamps
    v_ranges = state.setdefault("video_clip_ranges", {}).setdefault(meta["video_id"], [])
    for cl in rendered_clips:
        v_ranges.append([cl["start"], cl["end"]])

    # Save rich per-clip records (Drive direct video link + YouTube schedule status) for live dashboard
    recent = state.setdefault("recent_clips", [])
    for cl in rendered_clips:
        drv = cl.get("drive") or {}
        yt = cl.get("youtube") or {}
        recent.append({
            "title": cl["title"],
            "source_title": meta["title"],
            "source_url": video_url,
            "duration": cl["duration"],
            "resolution": f"{cl['width']}x{cl['height']}",
            "picker": picker_used,
            "hook_text": cl.get("hook_text", ""),
            "drive_saved": bool(drv.get("id")),
            "drive_file_id": drv.get("id"),
            "drive_file_link": drv.get("webViewLink") or (f"https://drive.google.com/file/d/{drv['id']}/view" if drv.get("id") else None),
            "drive_folder": drive_folder_link,
            "youtube_scheduled": bool(yt.get("video_id")),
            "youtube_url": yt.get("url"),
            "publish_at_utc": yt.get("publish_at_utc"),
            "publish_at_local": yt.get("publish_at_local"),
            "at": manifest["processed_at_utc"],
        })
    state["recent_clips"] = recent[-60:]

    # Save persistent state
    state.setdefault("processed_videos", {})[meta["video_id"]] = {
        "title": meta["title"],
        "processed_at_utc": manifest["processed_at_utc"],
        "clip_count": len(rendered_clips),
        "drive_folder": drive_folder_link,
    }
    state.setdefault("history", []).append({
        "video_id": meta["video_id"],
        "title": meta["title"],
        "clips": len(rendered_clips),
        "resolution": f"{target_w}x{target_h}",
        "drive_folder": drive_folder_link,
        "at": manifest["processed_at_utc"],
    })
    state["history"] = state["history"][-100:]
    save_state(state)

    # Optional Telegram alert
    lines = [f"Clipped {len(rendered_clips)} square Short(s): {meta['title']}"]
    for cl in rendered_clips:
        yt_txt = f" | YT: {cl['youtube']['publish_at_local']}" if "youtube" in cl else ""
        lines.append(f"- {cl['title']} ({cl['duration']}s){yt_txt}")
    if drive_folder_link:
        lines.append(f"Drive: {drive_folder_link}")
    send_telegram("\n".join(lines))

    shutil.rmtree(vid_work, ignore_errors=True)
    return manifest


def publish_from_drive_ready(cfg: dict, state: dict, limit: int | None, work_dir: Path) -> int:
    """Pull ready .mp4 clips from Drive/ready/, schedule on YouTube, move to Drive/posted/."""
    drive = DriveClient()
    yt = YouTubeClient()
    ready_id = drive.ensure_subfolder(cfg["drive"].get("ready_subfolder", "ready"))
    posted_id = drive.ensure_subfolder(cfg["drive"].get("posted_subfolder", "posted"))

    all_files = drive.list_files(ready_id)
    videos = [f for f in all_files if f.get("name", "").lower().endswith(".mp4")]
    json_by_stem = {
        Path(f["name"]).stem: f for f in all_files if f.get("name", "").lower().endswith(".json")
    }

    max_uploads = int(limit or cfg["schedule"].get("posts_per_day", 3))
    tz = get_tz(cfg["schedule"].get("timezone", "Asia/Kolkata"))
    published = 0

    for vf in videos:
        if published >= max_uploads:
            break
        fid = vf["id"]
        if fid in state.get("published_drive_files", {}):
            continue

        stem = Path(vf["name"]).stem
        local_vid = work_dir / vf["name"]
        drive.download_file(fid, local_vid)

        meta = {}
        sc_file = json_by_stem.get(stem)
        if sc_file:
            sc_local = work_dir / sc_file["name"]
            drive.download_file(sc_file["id"], sc_local)
            try:
                meta = json.loads(sc_local.read_text(encoding="utf-8"))
            except Exception:
                meta = {}

        title = meta.get("title") or stem.replace("_", " ").title()
        desc = meta.get("description") or "Watch till the end! What do you think?"
        tags = meta.get("tags") or ["Shorts", "Entertainment", "Trending"]
        hashtags = meta.get("hashtags") or ["Shorts", "Entertainment"]
        src_url = meta.get("source_url") or ""
        cat_id = meta.get("category_id") or str(cfg["youtube"].get("category_id", "24"))

        slot_utc = compute_next_schedule_slot(state, cfg, posts_per_day_override=max_uploads)
        yt_res = yt.upload_scheduled_short(
            local_vid, title, desc, tags, slot_utc, cfg,
            source_url=src_url, category_id=cat_id, hashtags=hashtags,
        )
        state["last_scheduled_utc"] = slot_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        state.setdefault("scheduled_items", []).append({
            "video_id": yt_res["video_id"],
            "title": yt_res["title"],
            "url": yt_res["url"],
            "publish_at_utc": yt_res["publish_at_utc"],
            "source_id": meta.get("source_url", fid),
        })
        state["scheduled_items"] = state["scheduled_items"][-200:]
        state.setdefault("published_drive_files", {})[fid] = {
            "name": vf["name"],
            "youtube_id": yt_res["video_id"],
            "publish_at_utc": yt_res["publish_at_utc"],
        }
        save_state(state)

        drive.move_file(fid, ready_id, posted_id)
        if sc_file:
            drive.move_file(sc_file["id"], ready_id, posted_id)

        local_slot = slot_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")
        print(f"[drive->yt] Scheduled {vf['name']} -> {yt_res['url']} (cat={cat_id}) @ {local_slot}")
        send_telegram(f"Scheduled from Drive:\n{title}\n{yt_res['url']}\nPublish: {local_slot}")
        local_vid.unlink(missing_ok=True)
        published += 1

    print(f"[drive->yt] Total scheduled this run: {published}")
    return published


def _load_queue() -> dict:
    q_path = ROOT_DIR / "queue.json"
    if not q_path.exists():
        return {"target_stock": 20, "videos": []}
    return json.loads(q_path.read_text(encoding="utf-8"))


def _count_future_scheduled_stock(state: dict) -> int:
    """Count Shorts already scheduled in the future so we maintain the target stock buffer."""
    now = utc_now()
    count = 0
    for item in state.get("scheduled_items", []):
        raw = item.get("publish_at_utc")
        if not raw:
            continue
        try:
            dt = __import__("datetime").datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt > now:
                count += 1
        except ValueError:
            continue
    return count


def _process_local_video(
    local_path: Path,
    cfg: dict,
    state: dict,
    count: int,
    min_sec: float | None,
    max_sec: float | None,
    do_drive: bool,
    do_schedule: bool,
    posts_per_day: int | None,
    captions_on: bool,
    hook_on: bool,
    output_dir: Path,
    work_dir: Path,
    drive_mode_ready: bool = False,
    meta_override: dict | None = None,
) -> dict:
    """Clip a local .mp4/.mkv/.mov file directly (zero YouTube download needed!)."""
    import subprocess
    import cv2

    if not local_path.exists():
        raise FileNotFoundError(f"Local video not found: {local_path}")

    if meta_override and meta_override.get("duration"):
        duration = float(meta_override["duration"])
    else:
        cap = cv2.VideoCapture(str(local_path))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        duration = float(frames / fps) if fps > 0 else 0.0
        cap.release()

    vid = str((meta_override or {}).get("video_id") or f"local_{slugify(local_path.stem, 24)}")
    vid_work = work_dir / vid
    vid_work.mkdir(parents=True, exist_ok=True)

    print(f"[1/5] Extracting audio from local file: {local_path.name} ({duration:.1f}s)")
    audio_path = vid_work / f"{vid}.m4a"
    subprocess.run(
        [get_ffmpeg_exe(), "-y", "-hide_banner", "-loglevel", "error", "-i", str(local_path), "-vn", "-c:a", "aac", "-b:a", "128k", str(audio_path)],
        check=True,
    )

    meta = {
        "video_id": vid,
        "title": str((meta_override or {}).get("title") or local_path.stem.replace("_", " ").replace("-", " ").strip() or "Highlight"),
        "duration": duration,
        "url": str((meta_override or {}).get("url") or ""),
        "heatmap": list((meta_override or {}).get("heatmap") or []),
    }
    words = list((meta_override or {}).get("words") or [])
    prev_ranges = [tuple(r) for r in state.get("video_clip_ranges", {}).get(vid, []) if isinstance(r, (list, tuple)) and len(r) == 2]
    print(f"[2/5] Picking top {count} high-retention Shorts moments (30-58s)...")
    picked, picker_used = select_best_clips(
        meta, [], audio_path, cfg, count=count, min_sec=min_sec, max_sec=max_sec,
        excluded_ranges=prev_ranges or None,
    )
    if not picked:
        raise RuntimeError(f"No valid clips picked for {local_path.name}")
    print(f"      Selected {len(picked)} clip(s) via [{picker_used}]")

    batch_name = f"{utc_now().strftime('%Y-%m-%d')}_{slugify(meta['title'], 32)}"
    batch_out = output_dir / batch_name
    batch_out.mkdir(parents=True, exist_ok=True)
    target_w = int(cfg["clips"].get("target_width", 1440))
    target_h = int(cfg["clips"].get("target_height", 1440))

    print(f"[3/5] Rendering strict {target_w}x{target_h} Shorts...")
    rendered_clips = []
    for idx, c in enumerate(picked, start=1):
        out_name = f"{idx:02d}_{c['slug']}.mp4"
        out_path = batch_out / out_name
        ass_path = None
        use_caps = bool(captions_on and words)
        if hook_on or use_caps:
            ass_path = build_premium_ass(
                out_ass_path=vid_work / f"clip_{idx:02d}.ass",
                words=words,
                clip_start=c["start"],
                clip_end=c["end"],
                cfg=cfg,
                hook_text=c.get("hook_text", ""),
                play_res_x=target_w,
                play_res_y=target_h,
                captions_enabled=use_caps,
                hook_enabled=hook_on,
            )
        info = render_smart_short(
            video_src=local_path,
            out_path=out_path,
            start_sec=c["start"],
            end_sec=c["end"],
            cfg=cfg,
            audio_src=audio_path,
            audio_start_sec=c["start"],
            ass_path=ass_path,
        )
        print(f"      Rendered {out_name} ({info['duration']}s, {info['size_mb']} MB)")
        rendered_clips.append({**c, **info, "filename": out_name, "source_url": ""})

    print("[4/5] Syncing ALL clips to Google Drive first...")
    drive_folder_link = None
    drive_client = None
    target_folder_id = None
    if do_drive and os.getenv("DRIVE_FOLDER_ID", "").strip():
        drive_client = DriveClient()
        if drive_mode_ready:
            target_folder_id = drive_client.ensure_subfolder(cfg["drive"].get("ready_subfolder", "01_Ready_To_Post"))
        else:
            batches_id = drive_client.ensure_subfolder(cfg["drive"].get("batches_subfolder", "05_Batches"))
            target_folder_id = drive_client.ensure_subfolder(batch_name, parent_id=batches_id)
        drive_folder_link = drive_client.get_folder_link(target_folder_id)
        for cl in rendered_clips:
            drv_res = drive_client.upload_file(Path(cl["file"]), target_folder_id, mime_type="video/mp4")
            cl["drive"] = drv_res
            print(f"      Drive synced: {drv_res.get('name')} ({drv_res.get('id')})")

    print("[5/5] Scheduling on YouTube (if enabled)...")
    yt_client = YouTubeClient() if (do_schedule and (os.getenv("GOOGLE_TOKEN_B64", "").strip() or (ROOT_DIR / "token.json").exists())) else None
    tz = get_tz(cfg["schedule"].get("timezone", "Asia/Kolkata"))
    for cl in rendered_clips:
        sidecar = {
            "title": cl["title"], "description": cl["description"], "tags": cl["tags"],
            "hashtags": cl.get("hashtags") or [],
            "category_id": cl.get("category_id", "24"), "hook_text": cl.get("hook_text", ""),
            "duration": cl["duration"], "picker": picker_used, "drive": cl.get("drive"),
        }
        if yt_client is not None:
            slot_utc = compute_next_schedule_slot(state, cfg, posts_per_day_override=posts_per_day)
            try:
                yt_res = yt_client.upload_scheduled_short(
                    Path(cl["file"]), cl["title"], cl["description"], cl["tags"],
                    slot_utc, cfg, category_id=sidecar["category_id"],
                    hashtags=cl.get("hashtags") or [],
                )
                state["last_scheduled_utc"] = slot_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                state.setdefault("scheduled_items", []).append({
                    "video_id": yt_res["video_id"], "title": yt_res["title"],
                    "url": yt_res["url"], "publish_at_utc": yt_res["publish_at_utc"], "source_id": vid,
                })
                save_state(state)
                cl["youtube"] = {**yt_res, "publish_at_local": slot_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")}
                print(f"      Scheduled YT: {yt_res['url']} @ {cl['youtube']['publish_at_local']}")
            except Exception as exc:
                if "uploadLimitExceeded" in str(exc) and drive_client is not None:
                    print("      [warn] YouTube daily limit hit — queuing clip to Drive/01_Ready_To_Post/")
                    ready_id = drive_client.ensure_subfolder(cfg["drive"].get("ready_subfolder", "01_Ready_To_Post"))
                    drive_client.upload_file(Path(cl["file"]), ready_id, mime_type="video/mp4")
                    sc_p = Path(cl["file"]).with_suffix(".json")
                    sc_p.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
                    drive_client.upload_file(sc_p, ready_id, mime_type="application/json")
                    yt_client = None
                else:
                    raise
        if drive_client is not None and drive_mode_ready and target_folder_id:
            sc_p = Path(cl["file"]).with_suffix(".json")
            sc_p.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")
            drive_client.upload_file(sc_p, target_folder_id, mime_type="application/json")

    ranges_bucket = state.setdefault("video_clip_ranges", {}).setdefault(vid, [])
    for c in picked:
        ranges_bucket.append([round(float(c["start"]), 2), round(float(c["end"]), 2)])
    save_state(state)
    shutil.rmtree(vid_work, ignore_errors=True)
    return {"clips": rendered_clips, "drive_folder": drive_folder_link}


def cache_sources_to_drive(
    urls: list[str],
    cfg: dict,
    work_dir: Path,
    on_first_ready_cmd: list[str] | None = None,
) -> int:
    """Download all YouTube URLs locally once and upload video + metadata/words to Drive/03_Source_Cache/."""
    import subprocess as _sp

    clean_urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if not clean_urls:
        raise SystemExit("ERROR: No URLs provided for cache-drive.")
    if not os.getenv("DRIVE_FOLDER_ID", "").strip():
        raise SystemExit("ERROR: DRIVE_FOLDER_ID is required to cache videos to Google Drive.")

    drv = DriveClient()
    sources_id = drv.ensure_subfolder(cfg["drive"].get("sources_subfolder", "03_Source_Cache"))
    max_h = int(cfg["drive"].get("source_max_height", 2160))
    cached = 0
    cloud_triggered = False

    for idx, u in enumerate(clean_urls, start=1):
        print(f"\n[cache-drive {idx}/{len(clean_urls)}] Preparing {u}")
        vid_work = work_dir / f"cache_{idx:02d}"
        vid_work.mkdir(parents=True, exist_ok=True)
        try:
            meta = fetch_video_metadata(u, vid_work)
            vid = meta["video_id"]
            mp4_name = f"{vid}.mp4"
            meta_name = f"{vid}.meta.json"

            if drv.find_file_by_name(mp4_name, sources_id):
                print(f"      Already in Drive/03_Source_Cache/{mp4_name} (skipped download)")
            else:
                local_mp4 = vid_work / mp4_name
                print(f"      Downloading full {max_h}p English source -> uploading to Drive/03_Source_Cache/{mp4_name}...")
                download_full_video(u, local_mp4, vid_work, max_height=max_h, audio_format_id=meta.get("en_audio_format_id"))
                drv.upload_file(local_mp4, sources_id, mime_type="video/mp4")
                print(f"      Saved {mp4_name} to Drive!")

            if not drv.find_file_by_name(meta_name, sources_id):
                words = parse_json3_words(meta.get("sub_path"))[:4000] if meta.get("sub_path") else []
                meta_payload = {
                    "video_id": vid,
                    "title": meta.get("title", vid),
                    "duration": meta.get("duration", 0),
                    "url": meta.get("url", u),
                    "heatmap": meta.get("heatmap") or [],
                    "words": words,
                }
                local_meta = vid_work / meta_name
                local_meta.write_text(json.dumps(meta_payload, ensure_ascii=False), encoding="utf-8")
                drv.upload_file(local_meta, sources_id, mime_type="application/json")
                print(f"      Saved {meta_name} ({len(words)} words) to Drive!")
            cached += 1
            if on_first_ready_cmd and not cloud_triggered:
                cloud_triggered = True
                print("[cloud] First video is in Drive! Triggering GitHub Cloud immediately while remaining videos download...")
                res = _sp.run(on_first_ready_cmd, cwd=str(ROOT_DIR), capture_output=True, text=True)
                if res.returncode == 0:
                    print(f"[cloud] Cloud job started! {res.stdout.strip()}")
                else:
                    print(f"[cloud warn] Could not trigger cloud yet: {res.stderr.strip() or res.stdout.strip()}")
        except Exception as exc:
            print(f"[cache-drive warn] Skipped {u}: {exc}")
        finally:
            shutil.rmtree(vid_work, ignore_errors=True)

    print(f"\n[cache-drive] Done! {cached}/{len(clean_urls)} source videos ready in Drive/03_Source_Cache/.")
    return cached


def _push_live_state_if_ci(state: dict, live_info: dict | None) -> None:
    """Persist live cloud progress into state.json and push in GitHub Actions so the web panel updates live."""
    state["cloud_live"] = live_info
    save_state(state)
    if os.getenv("GITHUB_ACTIONS", "").lower() != "true":
        return
    import subprocess as _sp
    try:
        _sp.run(["git", "config", "user.name", "github-actions[bot]"], cwd=str(ROOT_DIR), check=False, capture_output=True)
        _sp.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], cwd=str(ROOT_DIR), check=False, capture_output=True)
        _sp.run(["git", "add", "state.json"], cwd=str(ROOT_DIR), check=False, capture_output=True)
        msg = "chore: live cloud progress [skip ci]"
        _sp.run(["git", "commit", "-m", msg], cwd=str(ROOT_DIR), check=False, capture_output=True)
        _sp.run(["git", "pull", "--rebase", "--autostash", "origin", "main"], cwd=str(ROOT_DIR), check=False, capture_output=True)
        _sp.run(["git", "push", "origin", "main"], cwd=str(ROOT_DIR), check=False, capture_output=True, timeout=20)
    except Exception:
        pass


def run_cloud_batch_from_drive(
    total_clips: int,
    cfg: dict,
    state: dict,
    min_sec: float | None,
    max_sec: float | None,
    do_drive: bool,
    do_schedule: bool,
    posts_per_day: int | None,
    captions_on: bool,
    hook_on: bool,
    out_dir: Path,
    work_dir: Path,
    stock_target: int = 0,
    source_filter: str = "",
) -> int:
    """Round-robin clip & schedule total_clips Shorts directly from Drive/03_Source_Cache/ (zero YouTube calls)."""
    import re as _re

    if not os.getenv("DRIVE_FOLDER_ID", "").strip():
        raise SystemExit("ERROR: DRIVE_FOLDER_ID is required for cloud-batch.")

    drv = DriveClient()
    sources_id = drv.ensure_subfolder(cfg["drive"].get("sources_subfolder", "03_Source_Cache"))
    video_files = drv.list_files(sources_id, mime_prefix="video/")
    if not video_files:
        print("[cloud-batch] No cached videos in Drive/03_Source_Cache/ yet.")
        return 0

    if source_filter and source_filter.strip().lower() != "all":
        tokens = [t.strip() for t in _re.split(r"[\s,]+", source_filter.strip()) if t.strip()]
        want_ids: set[str] = set()
        for tok in tokens:
            m = _re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", tok)
            want_ids.add(m.group(1) if m else Path(tok).stem)
        filtered = [vf for vf in video_files if Path(vf["name"]).stem in want_ids or any(w in vf["name"] for w in want_ids)]
        if filtered:
            video_files = filtered
            print(f"[cloud-batch] Filtered to {len(video_files)} selected Drive video(s): {[f['name'] for f in video_files]}")
        else:
            raise SystemExit(
                f"ERROR: No Drive videos matched source filter {want_ids}. "
                "Refusing to fall back to all Drive sources."
            )

    if stock_target > 0:
        ready_id = drv.ensure_subfolder(cfg["drive"].get("ready_subfolder", "01_Ready_To_Post"))
        ready_videos = drv.list_files(ready_id, mime_prefix="video/")
        if len(ready_videos) >= stock_target:
            print(f"[cloud-batch] Stock already full ({len(ready_videos)}/{stock_target} in 01_Ready_To_Post); skipping.")
            return 0
        total_clips = min(total_clips, stock_target - len(ready_videos))

    # Prioritize newly uploaded videos (0 clips made so far) before already-clipped ones
    clip_ranges = state.get("video_clip_ranges", {})
    video_files.sort(key=lambda vf: len(clip_ranges.get(Path(vf["name"]).stem, [])))

    cache_dir = work_dir / "cloud_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    made = 0
    round_num = 1
    meta_cache: dict[str, dict] = {}
    _push_live_state_if_ci(state, {
        "running": True, "made": 0, "total": total_clips, "remaining": total_clips,
        "current_video": "", "stage": f"Starting cloud batch ({len(video_files)} Drive videos)",
        "updated_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    })

    while made < total_clips:
        made_this_round = 0
        print(f"\n=== CLOUD ROUND {round_num} ({made}/{total_clips} clips done across {len(video_files)} Drive videos) ===")
        for idx, vf in enumerate(video_files, start=1):
            if made >= total_clips:
                break
            vname = vf["name"]
            vid = Path(vname).stem
            local_mp4 = cache_dir / vname
            print(f"[cloud {idx}/{len(video_files)}] {vname}")
            _push_live_state_if_ci(state, {
                "running": True, "made": made, "total": total_clips, "remaining": max(0, total_clips - made),
                "current_video": vname, "stage": f"Round {round_num}: clipping & scheduling {vname}",
                "updated_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            try:
                if not local_mp4.exists():
                    print(f"      Downloading {vname} from Drive/03_Source_Cache/...")
                    drv.download_file(vf["id"], local_mp4)
                if vid not in meta_cache:
                    meta_file = drv.find_file_by_name(f"{vid}.meta.json", sources_id)
                    if meta_file:
                        local_meta = cache_dir / f"{vid}.meta.json"
                        drv.download_file(meta_file["id"], local_meta)
                        meta_cache[vid] = json.loads(local_meta.read_text(encoding="utf-8"))
                    else:
                        meta_cache[vid] = {"video_id": vid}

                res = _process_local_video(
                    local_mp4, cfg, state, 1, min_sec, max_sec,
                    do_drive, do_schedule, posts_per_day, captions_on, hook_on,
                    out_dir, work_dir, drive_mode_ready=True, meta_override=meta_cache[vid],
                )
                n_new = len(res.get("clips") or [])
                made += n_new
                made_this_round += n_new
                _push_live_state_if_ci(state, {
                    "running": made < total_clips, "made": made, "total": total_clips,
                    "remaining": max(0, total_clips - made),
                    "current_video": vname, "stage": f"Completed {made}/{total_clips} Shorts (last: {vname})",
                    "updated_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
            except Exception as exc:
                print(f"[cloud warn] Skipped {vname} this round: {exc}")
        if made_this_round == 0:
            print("[cloud-batch] No more unique clips available across Drive sources; stopping.")
            break
        round_num += 1

    _push_live_state_if_ci(state, {
        "running": False, "made": made, "total": total_clips, "remaining": max(0, total_clips - made),
        "current_video": "", "stage": f"Finished! {made}/{total_clips} Shorts created",
        "updated_at": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    print(f"\n[cloud-batch] Finished! Total Shorts created: {made}/{total_clips}")
    return made


def _fmt_eta(seconds: float) -> str:
    sec = max(0, int(seconds))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}m {s:02d}s" if m else f"{s}s"


def download_urls_to_inbox(
    urls: list[str],
    cfg: dict,
    work_dir: Path,
    inbox_dir: Path,
    max_height_override: int | None = None,
) -> int:
    """Download all YouTube URLs fast into inbox/ in parallel with resumable Drive uploads."""
    import queue as _queue
    import threading as _threading

    clean_urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if not clean_urls:
        raise SystemExit("ERROR: No YouTube URLs provided.")

    inbox_dir.mkdir(parents=True, exist_ok=True)
    meta_dir = work_dir / "inbox_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    queue_file = work_dir / "download_queue.json"
    session_file = work_dir / "upload_sessions.json"
    max_h = int(max_height_override or cfg["drive"].get("source_max_height", 1440))

    q_state = {"urls": clean_urls, "completed_urls": []}
    if queue_file.exists():
        try:
            old = json.loads(queue_file.read_text(encoding="utf-8"))
            if old.get("urls") == clean_urls:
                q_state["completed_urls"] = list(old.get("completed_urls") or [])
        except Exception:
            pass
    queue_file.write_text(json.dumps(q_state, indent=2), encoding="utf-8")
    q_lock = _threading.Lock()

    def _mark_done(url_str: str) -> None:
        with q_lock:
            if url_str not in q_state["completed_urls"]:
                q_state["completed_urls"].append(url_str)
            queue_file.write_text(json.dumps(q_state, indent=2), encoding="utf-8")

    drv = None
    sources_id = None
    if cfg.get("drive", {}).get("enabled", True) and os.getenv("DRIVE_FOLDER_ID", "").strip():
        try:
            drv = DriveClient()
            sources_id = drv.ensure_subfolder(cfg["drive"].get("sources_subfolder", "03_Source_Cache"))
        except Exception as exc:
            print(f"[download-inbox warn] Drive init skipped ({exc})", flush=True)
            drv = None

    upload_q: _queue.Queue = _queue.Queue()
    uploaded_count = 0

    def _upload_worker() -> None:
        nonlocal uploaded_count
        while True:
            item = upload_q.get()
            if item is None:
                upload_q.task_done()
                break
            url_str, vid, out_mp4, meta_file = item
            try:
                if drv is not None and sources_id:
                    drv_mp4 = f"{vid}.mp4"
                    drv_meta = f"{vid}.meta.json"
                    if not drv.find_file_by_name(drv_mp4, sources_id):
                        print(f"[upload] Starting resumable Drive upload: {out_mp4.name} -> {drv_mp4}", flush=True)
                        drv.upload_file_resumable(out_mp4, sources_id, session_file, mime_type="video/mp4", drive_name=drv_mp4)
                    else:
                        print(f"[upload-progress] pct=100.0 speed=cached eta=0s label={drv_mp4} (already in Drive)", flush=True)
                    if meta_file.exists() and not drv.find_file_by_name(drv_meta, sources_id):
                        drv.upload_file(meta_file, sources_id, mime_type="application/json", drive_name=drv_meta)
                    print(f"[upload] Synced {drv_mp4} to Google Drive!", flush=True)
                _mark_done(url_str)
                uploaded_count += 1
            except Exception as exc:
                print(f"[upload warn] {vid} upload paused/failed ({exc}) — will resume on Continue.", flush=True)
            finally:
                upload_q.task_done()

    uploader = _threading.Thread(target=_upload_worker, daemon=True)
    uploader.start()

    # First, resume any interrupted upload sessions whose local files already exist!
    if drv is not None and sources_id and session_file.exists():
        try:
            pending_sess = json.loads(session_file.read_text(encoding="utf-8"))
            for drv_mp4, info in list(pending_sess.items()):
                lp = Path(info.get("local_path", ""))
                if lp.exists() and info.get("parent_id") == sources_id:
                    vid_s = Path(drv_mp4).stem
                    print(f"[upload] Resuming interrupted upload: {drv_mp4}...", flush=True)
                    upload_q.put(("", vid_s, lp, meta_dir / f"{vid_s}.meta.json"))
        except Exception:
            pass

    pending_urls = [u for u in clean_urls if u not in q_state["completed_urls"]]
    downloaded = 0
    for idx, u in enumerate(pending_urls, start=1):
        print(f"\n[download-inbox {idx}/{len(pending_urls)}] Fetching info: {u}", flush=True)
        vid_work = work_dir / f"dl_{idx:02d}"
        vid_work.mkdir(parents=True, exist_ok=True)
        try:
            meta = fetch_video_metadata(u, vid_work)
            vid = meta["video_id"]
            title = meta.get("title") or vid
            safe_title = slugify(title, 60)
            existing = [p for p in inbox_dir.glob("*.mp4") if f"[{vid}]" in p.name]
            if existing:
                print(f"[download-inbox] Already on disk: {existing[0].name}", flush=True)
                out_mp4 = existing[0]
            else:
                out_mp4 = inbox_dir / f"{safe_title}_[{vid}].mp4"
                print(f"[download-inbox] Downloading {idx}/{len(pending_urls)} ({max_h}p): {title}", flush=True)
                download_full_video(
                    u, out_mp4, vid_work, max_height=max_h,
                    audio_format_id=meta.get("en_audio_format_id"),
                    stream_progress=True,
                )
                print(f"[download-inbox] Saved {out_mp4.name}", flush=True)

            meta_file = meta_dir / f"{vid}.meta.json"
            if not meta_file.exists():
                words = parse_json3_words(meta.get("sub_path"))[:4000] if meta.get("sub_path") else []
                meta_file.write_text(json.dumps({
                    "video_id": vid,
                    "title": title,
                    "duration": meta.get("duration", 0),
                    "url": meta.get("url", u),
                    "heatmap": meta.get("heatmap") or [],
                    "words": words,
                }, ensure_ascii=False), encoding="utf-8")

            downloaded += 1
            pct = round(100.0 * idx / len(pending_urls), 1)
            print(f"[dl-progress] done={idx}/{len(pending_urls)} pct={pct} label=Downloaded {title}", flush=True)
            upload_q.put((u, vid, out_mp4, meta_file))
        except Exception as exc:
            print(f"[download-inbox warn] Skipped {u}: {exc}", flush=True)
        finally:
            shutil.rmtree(vid_work, ignore_errors=True)

    print("\n[download-inbox] Downloads finished! Waiting for final Drive upload to complete...", flush=True)
    upload_q.put(None)
    upload_q.join()

    if len(q_state["completed_urls"]) >= len(clean_urls) and not (session_file.exists() and json.loads(session_file.read_text(encoding="utf-8"))):
        queue_file.unlink(missing_ok=True)
        print(f"[download-inbox] All {len(clean_urls)} videos downloaded & uploaded to Google Drive!", flush=True)
    else:
        rem = len(clean_urls) - len(q_state["completed_urls"])
        print(f"[download-inbox] Finished pass ({rem} remaining — click Continue anytime).", flush=True)
    return downloaded


def run_local_batch_from_files(
    files: list[Path],
    total_clips: int,
    cfg: dict,
    state: dict,
    min_sec: float | None,
    max_sec: float | None,
    do_drive: bool,
    do_schedule: bool,
    posts_per_day: int | None,
    captions_on: bool,
    hook_on: bool,
    out_dir: Path,
    work_dir: Path,
    drive_mode_ready: bool = False,
) -> int:
    """Round-robin clip total_clips Shorts from downloaded local video files with live ETA."""
    import re
    import time

    valid_files = [p for p in files if p.exists()]
    if not valid_files:
        raise SystemExit("ERROR: No downloaded video files found. Download videos first.")

    meta_dir = work_dir / "inbox_meta"
    meta_map: dict[str, dict] = {}
    for fp in valid_files:
        m = re.search(r"\[([A-Za-z0-9_-]{6,15})\]", fp.stem)
        if m:
            vid = m.group(1)
            mp = meta_dir / f"{vid}.meta.json"
            if mp.exists():
                try:
                    meta_map[str(fp)] = json.loads(mp.read_text(encoding="utf-8"))
                except Exception:
                    pass

    made = 0
    round_num = 1
    t_start = time.time()
    print(f"[clip-progress] done=0/{total_clips} pct=0.0 eta=estimating...", flush=True)

    while made < total_clips:
        made_this_round = 0
        print(f"\n=== LOCAL ROUND {round_num} ({made}/{total_clips} clips across {len(valid_files)} files) ===", flush=True)
        for idx, fp in enumerate(valid_files, start=1):
            if made >= total_clips:
                break
            print(f"[local-batch {idx}/{len(valid_files)}] Making 1 Short from {fp.name}", flush=True)
            try:
                res = _process_local_video(
                    fp, cfg, state, 1, min_sec, max_sec,
                    do_drive, do_schedule, posts_per_day, captions_on, hook_on,
                    out_dir, work_dir, drive_mode_ready=drive_mode_ready,
                    meta_override=meta_map.get(str(fp)),
                )
                n_new = len(res.get("clips") or [])
                made += n_new
                made_this_round += n_new
                elapsed = time.time() - t_start
                avg = elapsed / max(1, made)
                eta_str = _fmt_eta(avg * max(0, total_clips - made))
                pct = round(100.0 * made / max(1, total_clips), 1)
                print(f"[clip-progress] done={made}/{total_clips} pct={pct} eta={eta_str}", flush=True)
            except Exception as exc:
                print(f"[local-batch warn] Skipped {fp.name}: {exc}", flush=True)
        if made_this_round == 0:
            print("[local-batch] No more unique clips available; stopping.", flush=True)
            break
        round_num += 1

    print(f"\n[local-batch] Finished! Created {made}/{total_clips} Shorts.", flush=True)
    return made


def run_round_robin_batch(
    urls: list[str],
    total_clips: int,
    cfg: dict,
    state: dict,
    min_sec: float | None,
    max_sec: float | None,
    do_drive: bool,
    do_schedule: bool,
    posts_per_day: int | None,
    captions_on: bool,
    hook_on: bool,
    out_dir: Path,
    work_dir: Path,
    drive_mode_ready: bool,
) -> int:
    """Make 1 Short from each video in order, wrapping back to the first until total_clips are done."""
    clean_urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if not clean_urls:
        raise SystemExit("ERROR: No URLs provided for batch mode.")

    made = 0
    round_num = 1
    while made < total_clips:
        made_this_round = 0
        print(f"\n=== ROUND {round_num} ({made}/{total_clips} clips done across {len(clean_urls)} videos) ===")
        for idx, u in enumerate(clean_urls, start=1):
            if made >= total_clips:
                break
            print(f"[batch {idx}/{len(clean_urls)}] Processing 1 Short from {u}")
            try:
                res = _process_video(
                    u, cfg, state, 1, min_sec, max_sec,
                    do_drive, do_schedule, posts_per_day, captions_on, hook_on, True,
                    out_dir, work_dir, drive_mode_ready=drive_mode_ready,
                )
                n_new = len(res.get("clips") or [])
                made += n_new
                made_this_round += n_new
            except Exception as exc:
                print(f"[batch warn] Skipped {u} this round: {exc}")
        if made_this_round == 0:
            print("[batch] No more unique clips available across given videos; stopping.")
            break
        round_num += 1
    print(f"\n[batch] Finished! Total Shorts created: {made}/{total_clips}")
    return made


def main() -> None:
    p = argparse.ArgumentParser(description="Smart 1:1 square 24/7 YouTube Shorts Clipper & Scheduler")
    p.add_argument("--mode", choices=["auto", "url", "batch", "download-inbox", "local-batch", "cache-drive", "cloud-batch", "local", "publish-drive"], default="auto")
    p.add_argument("--url", default="", help="Specific YouTube video URL (for --mode url)")
    p.add_argument("--urls-file", default="", help="Path to text file with 1 YouTube URL per line")
    p.add_argument("--files-file", default="", help="Path to text file with 1 local video path per line")
    p.add_argument("--total-clips", type=int, default=20, help="Total Shorts to produce in --mode batch/cloud-batch")
    p.add_argument("--max-height", type=int, default=None, help="Max source video height (1440 or 2160)")
    p.add_argument("--stock-target", type=int, default=0, help="If >0 in cloud-batch, top up 01_Ready_To_Post up to this count")
    p.add_argument("--source-id", default="", help="Optional YouTube ID/URL filter for cloud-batch")
    p.add_argument("--trigger-cloud", action="store_true", help="In cache-drive, trigger GitHub Cloud as soon as first video is in Drive")
    p.add_argument("--local-file", default="", help="Path to local .mp4/.mov/.mkv file (for --mode local)")
    p.add_argument("--count", type=int, default=None, help="Number of clips to create")
    p.add_argument("--min-sec", type=float, default=None, help="Min clip duration (default 30s)")
    p.add_argument("--max-sec", type=float, default=None, help="Max clip duration (default 58s)")
    p.add_argument("--drive", default=None, help="Sync clips to Drive first (true/false)")
    p.add_argument("--schedule", default=None, help="Schedule clips on YouTube (true/false)")
    p.add_argument("--captions", default=None, help="Burn premium editorial captions (true/false)")
    p.add_argument("--hook", default=None, help="Burn 3-second top hook pill (true/false)")
    p.add_argument("--posts-per-day", type=int, default=None, help="Override daily YouTube slots")
    p.add_argument("--drive-ready", action="store_true", help="Upload to Drive/ready/ queue")
    p.add_argument("--force", action="store_true", help="Re-process even if already in state.json")
    p.add_argument("--output-dir", default=str(ROOT_DIR / "output"))
    p.add_argument("--work-dir", default=str(ROOT_DIR / "work"))
    args = p.parse_args()

    cfg = load_config()
    state = load_state()

    do_drive = parse_bool(
        args.drive if args.drive is not None else os.getenv("DRIVE_UPLOAD_ENABLED"),
        default=bool(cfg["drive"].get("enabled", True)),
    )
    do_schedule = parse_bool(
        args.schedule if args.schedule is not None else os.getenv("YT_SCHEDULE_ENABLED"),
        default=bool(cfg["schedule"].get("enabled", True)),
    )
    captions_on = parse_bool(
        args.captions if args.captions is not None else os.getenv("CAPTIONS_ENABLED"),
        default=bool(cfg.get("captions", {}).get("enabled", True)),
    )
    hook_on = parse_bool(
        args.hook if args.hook is not None else os.getenv("HOOK_OVERLAY_ENABLED"),
        default=bool(cfg.get("captions", {}).get("hook_overlay", True)),
    )
    ppd = args.posts_per_day or int(os.getenv("POSTS_PER_DAY") or cfg["schedule"].get("posts_per_day", 3))
    count = args.count or int(cfg["clips"].get("default_count", 3))

    out_dir = Path(args.output_dir)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.mode == "publish-drive":
        publish_from_drive_ready(cfg, state, limit=ppd, work_dir=work_dir)
        return

    if args.mode == "download-inbox":
        uf = Path(args.urls_file.strip())
        if not uf.exists():
            raise SystemExit(f"ERROR: urls-file not found: {uf}")
        url_list = [ln.strip() for ln in uf.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        download_urls_to_inbox(url_list, cfg, work_dir, ROOT_DIR / "inbox", max_height_override=args.max_height)
        return

    if args.mode == "local-batch":
        inbox_dir = ROOT_DIR / "inbox"
        if args.files_file.strip():
            ff = Path(args.files_file.strip())
            file_list = [Path(ln.strip()) for ln in ff.read_text(encoding="utf-8").splitlines() if ln.strip()]
        else:
            file_list = sorted([p for ext in ("*.mp4", "*.mov", "*.mkv", "*.webm") for p in inbox_dir.glob(ext)])
        run_local_batch_from_files(
            file_list, args.total_clips, cfg, state, args.min_sec, args.max_sec,
            do_drive, do_schedule, ppd, captions_on, hook_on, out_dir, work_dir,
            drive_mode_ready=args.drive_ready,
        )
        return

    if args.mode == "cache-drive":
        uf = Path(args.urls_file.strip())
        if not uf.exists():
            raise SystemExit(f"ERROR: urls-file not found: {uf}")
        url_list = [ln.strip() for ln in uf.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        on_first = None
        if args.trigger_cloud and os.getenv("GITHUB_REPO", "").strip():
            repo = os.getenv("GITHUB_REPO", "").strip()
            wf = os.getenv("GITHUB_WORKFLOW_FILE", "auto_clip_and_schedule.yml").strip()
            on_first = [
                "gh", "workflow", "run", wf, "--repo", repo,
                "-f", "mode=cloud-batch",
                "-f", f"num_clips={args.total_clips}",
                "-f", f"min_sec={args.min_sec or 30}",
                "-f", f"max_sec={args.max_sec or 58}",
                "-f", "drive_upload=true",
                "-f", f"yt_schedule={'true' if do_schedule else 'false'}",
                "-f", f"captions={'true' if captions_on else 'false'}",
                "-f", f"hook_overlay={'true' if hook_on else 'false'}",
                "-f", f"posts_per_day={ppd}",
            ]
        cache_sources_to_drive(url_list, cfg, work_dir, on_first_ready_cmd=on_first)
        return

    if args.mode == "cloud-batch":
        run_cloud_batch_from_drive(
            args.total_clips, cfg, state, args.min_sec, args.max_sec,
            do_drive, do_schedule, ppd, captions_on, hook_on, out_dir, work_dir,
            stock_target=args.stock_target,
            source_filter=args.source_id,
        )
        return

    if args.mode == "batch" or args.urls_file.strip():
        uf = Path(args.urls_file.strip())
        if not uf.exists():
            raise SystemExit(f"ERROR: urls-file not found: {uf}")
        url_list = [ln.strip() for ln in uf.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        run_round_robin_batch(
            url_list, args.total_clips, cfg, state, args.min_sec, args.max_sec,
            do_drive, do_schedule, ppd, captions_on, hook_on, out_dir, work_dir,
            drive_mode_ready=args.drive_ready,
        )
        return

    if args.mode == "local" or args.local_file.strip():
        lp = Path(args.local_file.strip().strip('"'))
        _process_local_video(
            lp, cfg, state, count, args.min_sec, args.max_sec,
            do_drive, do_schedule, ppd, captions_on, hook_on,
            out_dir, work_dir, drive_mode_ready=args.drive_ready,
        )
        return

    if args.mode == "url" or args.url.strip():
        target_url = args.url.strip()
        if not target_url:
            raise SystemExit("ERROR: --url is required when --mode url")
        _process_video(
            target_url, cfg, state, count, args.min_sec, args.max_sec,
            do_drive, do_schedule, ppd, captions_on, hook_on, args.force,
            out_dir, work_dir, drive_mode_ready=args.drive_ready,
        )
        return

    processed_any = False
    min_src_dur = float(cfg["clips"].get("min_source_duration_seconds", 180))
    target_stock = int(cfg["clips"].get("target_stock", 20))

    # 1. Check RSS for ANY brand-new full MrBeast upload first (skip Shorts/trailers < 3 min)
    for ch in cfg.get("channels", []):
        cid = ch["channel_id"]
        print(f"[auto] Checking RSS for {ch['name']} ({cid})")
        try:
            items = fetch_latest_channel_videos(cid, limit=6)
        except Exception as exc:
            print(f"[auto] RSS fetch failed for {ch['name']}: {exc}")
            continue

        for item in items:
            if item["video_id"] in state.get("processed_videos", {}) and not args.force:
                continue
            try:
                probe_dir = work_dir / item["video_id"]
                probe = fetch_video_metadata(item["url"], probe_dir)
                if probe.get("duration", 0) < min_src_dur:
                    shutil.rmtree(probe_dir, ignore_errors=True)
                    print(f"[auto] Skipping Short/promo ({probe.get('duration')}s): {item['title']}")
                    state.setdefault("processed_videos", {})[item["video_id"]] = {
                        "title": item["title"],
                        "skipped_reason": f"duration<{int(min_src_dur)}s",
                        "processed_at_utc": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    save_state(state)
                    continue
            except Exception as exc:
                print(f"[auto] Probe failed for {item['video_id']}: {exc}")
                continue

            print(f"[auto] New full video found: {item['title']} ({item['video_id']})")
            _process_video(
                item["url"], cfg, state, count, args.min_sec, args.max_sec,
                do_drive, do_schedule, ppd, captions_on, hook_on, args.force,
                out_dir, work_dir, drive_mode_ready=args.drive_ready,
                preloaded_meta=probe,
            )
            processed_any = True
            break

    # 2. If no new upload, auto-refill from popular queue.json until future stock hits target_stock (20)
    if not processed_any:
        stock_now = _count_future_scheduled_stock(state)
        print(f"[auto] Future scheduled stock: {stock_now}/{target_stock}")
        if stock_now < target_stock:
            q = _load_queue()
            for qv in q.get("videos", []):
                qid = qv.get("video_id") or extract_video_id(qv["url"])
                if qid in state.get("processed_videos", {}) and not args.force:
                    continue
                q_count = int(args.count or qv.get("clips") or count)
                print(f"[auto] Refilling stock from queue: {qv.get('title', qid)} ({q_count} clips)")
                _process_video(
                    qv["url"], cfg, state, q_count, args.min_sec, args.max_sec,
                    do_drive, do_schedule, ppd, captions_on, hook_on, args.force,
                    out_dir, work_dir, drive_mode_ready=args.drive_ready,
                )
                processed_any = True
                break

    if not processed_any:
        print("[auto] Stock is full or queue exhausted.")


if __name__ == "__main__":
    main()
