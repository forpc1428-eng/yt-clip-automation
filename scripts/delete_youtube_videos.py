"""Safely inventory/back up/delete videos on the authenticated YouTube channel.

Deletes are permanent. The default action is a dry run; pass --yes only after
you have reviewed the listed video IDs.

Examples:
    python scripts/delete_youtube_videos.py                 # dry run, all videos
    python scripts/delete_youtube_videos.py --scope all --yes
    python scripts/delete_youtube_videos.py --scope scheduled --yes
    python scripts/delete_youtube_videos.py --ids ID1 ID2 --yes
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.auth import load_google_credentials  # noqa: E402

MANAGE_SCOPE = "https://www.googleapis.com/auth/youtube"


def list_uploads(youtube) -> list[dict]:
    channel = youtube.channels().list(mine=True, part="id,contentDetails").execute()["items"][0]
    playlist_id = channel["contentDetails"]["relatedPlaylists"]["uploads"]

    video_ids: list[str] = []
    page = None
    while True:
        response = youtube.playlistItems().list(
            part="snippet", playlistId=playlist_id, maxResults=50, pageToken=page
        ).execute()
        video_ids.extend(
            item["snippet"]["resourceId"]["videoId"]
            for item in response.get("items", [])
        )
        page = response.get("nextPageToken")
        if not page:
            break

    rows: list[dict] = []
    for offset in range(0, len(video_ids), 50):
        response = youtube.videos().list(
            part="snippet,status,statistics", id=",".join(video_ids[offset : offset + 50])
        ).execute()
        for item in response.get("items", []):
            snippet = item.get("snippet", {})
            status = item.get("status", {})
            stats = item.get("statistics", {})
            rows.append(
                {
                    "id": item["id"],
                    "title": snippet.get("title", ""),
                    "description": snippet.get("description", ""),
                    "tags": snippet.get("tags", []),
                    "categoryId": snippet.get("categoryId", ""),
                    "privacy": status.get("privacyStatus", ""),
                    "publishAt": status.get("publishAt", ""),
                    "views": stats.get("viewCount", "0"),
                    "url": f"https://youtube.com/watch?v={item['id']}",
                }
            )
    return rows


def filter_targets(rows: list[dict], scope: str, ids: list[str]) -> list[dict]:
    if ids:
        wanted = set(ids)
        return [row for row in rows if row["id"] in wanted]
    if scope == "scheduled":
        return [row for row in rows if row["publishAt"]]
    if scope == "published":
        return [row for row in rows if not row["publishAt"]]
    return list(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scope", choices=["all", "scheduled", "published"], default="all"
    )
    parser.add_argument("--ids", nargs="*", default=[], help="Delete only these video IDs")
    parser.add_argument("--yes", action="store_true", help="Actually delete (default is dry run)")
    args = parser.parse_args()

    creds = load_google_credentials()
    scopes = set(getattr(creds, "scopes", []) or [])
    if scopes and MANAGE_SCOPE not in scopes:
        raise SystemExit(
            "This token cannot delete videos: missing YouTube manage scope.\n"
            "Run `python scripts/setup_auth.py` once, consent again, then update "
            "the GOOGLE_TOKEN_B64 GitHub secret from the new token.b64."
        )

    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    channel = youtube.channels().list(mine=True, part="id,snippet").execute()["items"][0]
    print(f"CHANNEL: {channel['snippet']['title']} ({channel['id']})")

    rows = list_uploads(youtube)
    targets = filter_targets(rows, args.scope, args.ids)
    missing = [video_id for video_id in args.ids if video_id not in {row["id"] for row in targets}]
    if missing:
        raise SystemExit(f"Video IDs not found on this channel: {', '.join(missing)}")

    print(f"CHANNEL UPLOADS: {len(rows)} | TARGETS: {len(targets)}")
    for row in targets:
        kind = "SCHEDULED" if row["publishAt"] else "PUBLISHED"
        print(f"  {kind} {row['id']} {row['publishAt'] or row['privacy']} | {row['title'][:70]}")

    if not targets:
        print("Nothing to do.")
        return
    if not args.yes:
        print("DRY RUN ONLY. Re-run with --yes to delete permanently.")
        return

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = ROOT / "state" / f"youtube_backup_{stamp}.json"
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(
        json.dumps(
            {
                "channel_id": channel["id"],
                "backed_up_at_utc": stamp,
                "videos": targets,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"BACKUP: {backup_path}")

    deleted, failed = [], []
    for index, row in enumerate(targets, 1):
        for attempt in range(3):
            try:
                youtube.videos().delete(id=row["id"]).execute()
                deleted.append(row["id"])
                print(f"[{index}/{len(targets)}] DELETED {row['id']}")
                break
            except HttpError as exc:
                if exc.resp.status in (403, 429) and attempt < 2:
                    time.sleep(2**attempt)
                    continue
                failed.append((row["id"], str(exc)[:200]))
                print(f"[{index}/{len(targets)}] FAILED {row['id']}: {str(exc)[:160]}")
                break

    remaining = filter_targets(list_uploads(youtube), args.scope, args.ids)
    print(f"DELETED={len(deleted)} FAILED={len(failed)} STILL_MATCHING={len(remaining)}")
    if failed or remaining:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
