import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from .auth import load_google_credentials
from .utils import get_tz, load_state, retry_call


def compute_next_schedule_slot(
    state: dict,
    cfg: dict,
    posts_per_day_override: int | None = None,
    now_utc: datetime | None = None,
) -> datetime:
    """Return the next collision-free UTC publish time honoring daily peak slots."""
    sched = cfg["schedule"]
    tz = get_tz(sched.get("timezone", "Asia/Kolkata"))
    slots = list(sched.get("daily_slots_local", ["10:00", "15:30", "20:30"]))
    ppd = int(posts_per_day_override or sched.get("posts_per_day", len(slots)))
    ppd = max(1, min(ppd, len(slots)))
    active_slots = sorted(slots[:ppd])
    lead_min = int(sched.get("min_lead_minutes", 30))

    now = now_utc or datetime.now(timezone.utc)
    floor_utc = now + timedelta(minutes=lead_min)

    last_raw = state.get("last_scheduled_utc")
    if last_raw:
        try:
            last_dt = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
            # Add 5 min so we strictly move to the *next* slot after last_scheduled_utc
            candidate_floor = max(floor_utc, last_dt + timedelta(minutes=5))
        except ValueError:
            candidate_floor = floor_utc
    else:
        candidate_floor = floor_utc

    local_floor = candidate_floor.astimezone(tz)
    for day_offset in range(0, 365):
        day = (local_floor + timedelta(days=day_offset)).date()
        for hhmm in active_slots:
            hh, mm = map(int, hhmm.split(":"))
            dt_local = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
            dt_utc = dt_local.astimezone(timezone.utc)
            if dt_utc >= candidate_floor:
                return dt_utc

    return candidate_floor + timedelta(hours=4)


def _format_title(raw_title: str, max_len: int = 60) -> str:
    """Keep titles front-loaded, searchable and readable on phones.

    Per 2026 YouTube Shorts guidance: a clear 40–60 character title beats vague
    curiosity bait, and the description (not the title) is the right place for
    a small set of relevant hashtags.
    """
    import re
    t = re.sub(r"[\r\n\t<>]+", " ", str(raw_title or ""))
    # Hashtags belong in the description, not the title. Remove existing ones too.
    t = re.sub(r"#\w+", " ", t)
    t = re.sub(r"[^\x20-\x7E\u00A0-\uFFFF]+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" .,|-")
    if len(t) < 3:
        t = "Wait For The Ending"
    return t[:max_len].strip()


def _format_description(
    desc: str,
    tags: list[str],
    extra_hashtags: list[str],
    hashtags: list[str] | None = None,
    source_url: str = "",
    hashtag_count: int = 4,
) -> str:
    """One/two-line SEO description + a small, relevant hashtag line at the end."""
    parts = []
    if desc:
        parts.append(desc.strip())
    if source_url:
        parts.append(f"Full video: {source_url}")

    hash_set: list[str] = []
    candidates = list(hashtags or []) + list(extra_hashtags or []) + [f"#{t}" for t in (tags or [])[:6]]
    for h in candidates:
        clean = str(h).strip()
        clean = clean if clean.startswith("#") else f"#{clean}"
        clean = re.sub(r"[^#A-Za-z0-9]", "", clean)
        if len(clean) < 2:
            continue
        if clean.lower() not in {x.lower() for x in hash_set}:
            hash_set.append(clean)
    if hash_set:
        parts.append(" ".join(hash_set[:max(1, min(5, hashtag_count))]))
    return "\n\n".join(parts)


class YouTubeClient:
    def __init__(self):
        creds = load_google_credentials()
        self.service = build("youtube", "v3", credentials=creds, cache_discovery=False)

    def upload_scheduled_short(
        self,
        video_path: Path,
        title: str,
        description: str,
        tags: list[str],
        publish_at_utc: datetime,
        cfg: dict,
        source_url: str = "",
        category_id: str | None = None,
        hashtags: list[str] | None = None,
    ) -> dict:
        yt_cfg = cfg["youtube"]
        max_tlen = int(yt_cfg.get("max_title_length", 70))
        final_title = _format_title(title, max_tlen)
        try:
            used_titles = {str(x.get("title", "")).strip().lower() for x in load_state().get("scheduled_items", [])}
            if final_title.lower() in used_titles:
                for suffix in ("(Unseen Moment)", "(Wild Twist)", "(Insane Ending)", "(Close Call)", "(Must Watch)"):
                    cand = _format_title(f"{final_title[:max_tlen - len(suffix) - 1]} {suffix}", max_tlen)
                    if cand.lower() not in used_titles:
                        final_title = cand
                        break
        except Exception:
            pass
        final_desc = _format_description(
            description,
            tags,
            list(yt_cfg.get("extra_hashtags", ["#Shorts"])),
            hashtags=hashtags,
            source_url=source_url,
            hashtag_count=int(yt_cfg.get("hashtag_count", 4)),
        )
        publish_iso = publish_at_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        chosen_cat = str(category_id or yt_cfg.get("category_id", "24"))

        body = {
            "snippet": {
                "title": final_title,
                "description": final_desc,
                "tags": tags[:12],
                "categoryId": chosen_cat,
                "defaultLanguage": yt_cfg.get("default_language", "en"),
                "defaultAudioLanguage": yt_cfg.get("default_language", "en"),
            },
            "status": {
                "privacyStatus": "private",
                "publishAt": publish_iso,
                "selfDeclaredMadeForKids": bool(yt_cfg.get("made_for_kids", False)),
            },
        }

        def _upload():
            media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=8 * 1024 * 1024)
            req = self.service.videos().insert(part="snippet,status", body=body, media_body=media)
            resp = None
            while resp is None:
                _, resp = req.next_chunk()
            return resp

        resp = retry_call(_upload, retries=3, base_delay=4.0, label=f"YouTube upload {video_path.name}")

        vid_id = resp["id"]
        return {
            "video_id": vid_id,
            "url": f"https://youtube.com/shorts/{vid_id}",
            "title": final_title,
            "publish_at_utc": publish_iso,
        }
