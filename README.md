# yt-clip-automation

Fully automated **smart 1:1 square YouTube Shorts** pipeline (1440×1440, zero extra text/clutter) built from scratch for **GitHub Actions (24/7)** + **Google Colab** + **Google Drive** + **YouTube 3/day auto-scheduling**.

## Architecture

```text
Watched Channel RSS (MrBeast)  OR  Any YouTube URL (Actions form / Colab)
                │
                ▼
[src/downloader.py]   yt-dlp metadata + English json3 subs + full English audio + padded high-res sections
                │
                ▼
[src/picker.py]       Gemini Flash viral hook & payoff selector (30s–58s, ideal 34s–52s, skips promos)
                      └─ Automatic fallback (no key needed): audio loudness peaks + reaction cues + heatmap
                │
                ▼
[src/clipper.py]      Scene-cut snapping + OpenCV face tracking + steady saliency fallback
                      → Clean 1440×1440 H.264 High (CRF 16, bt709) + -14 LUFS normalized stereo audio
                │
                ├──► [src/drive_client.py]    Saves clips + metadata.json to your Google Drive folder
                │                             (or Drive/ready/ queue for GitHub 3/day scheduler!)
                │
                └──► [src/youtube_client.py]  Optional: Schedules 3 Shorts/day at peak slots
                                              (default: 10:00, 15:30, 20:30 IST) via private + publishAt
```

## Upgrade Highlights
- **Strict Square Output:** `1440×1440` (1:1), H.264 High (`CRF 16`, `bt709`), subtle cinema contrast/sharpen polish, AAC `256k` / `48kHz`, `-14 LUFS` normalized audio.
- **30s–58s Retention Window:** Sweet spot `34s–52s`, strictly `>= 30s` and `< 59s`, zero overlapping clips, zero sponsor/promo plugs.
- **Editorial Gold Captions + 3s Hook Pill:** Minimalist translucent slate pill + warm gold (`#FFD166`) word-level highlight (not garish rainbow spam) + upper-center first-3-second hook overlay.
- **Strict Drive-First Order:** Every clip syncs to Google Drive (and returns a confirmed file ID) *before* YouTube scheduling begins.
- **SEO-Aware AI Metadata + Dynamic Category:** Gemini follows current Shorts guidance: clear 40–60 char searchable titles, 1–2 sentence keyword-natural descriptions with a genuine comment question, 3–5 specific hashtags at the end of the description, and the best YouTube Category ID (`24` Entertainment, `20` Gaming, `17` Sports, `28` Sci&Tech, etc.). Hashtags are a secondary signal; no fake view-count promises.
- **Built-in Control Panel:** Double-click `Start_Control_Panel.bat` to open `http://127.0.0.1:8787` — test/make custom 1-off clips, preview upcoming IST schedule slots, edit defaults, check secret status, or dispatch straight to GitHub Actions!

## Project Layout

- `config.json` — watched channels, Shorts duration bounds (`30s–58s`), 3 daily schedule slots (`Asia/Kolkata`), render settings (`1440×1440`)
- `state.json` — tracks processed video IDs, published Drive files, and `last_scheduled_utc` (prevents duplicates & slot collisions)
- `src/pipeline.py` — main CLI (`--mode auto`, `--mode url`, `--mode publish-drive`)
- `src/downloader.py` — free RSS watcher + resilient `yt-dlp` downloader (full audio + padded sections)
- `src/picker.py` — Gemini Flash retention scorer + no-key audio/transcript fallback + promo filter
- `src/clipper.py` — smart `1:1` scene-aware face/subject cropper for landscape or portrait sources (zero extra text/overlays)
- `src/drive_client.py` — Google Drive folder sync (`ready/` → `posted/` queue support)
- `src/youtube_client.py` — resumable YouTube Shorts uploader + collision-free 3/day scheduler
- `src/notify.py` — optional Telegram completion alerts
- `scripts/setup_auth.py` — one-time Google OAuth setup (`token.json` + `token.b64`); includes YouTube manage scope for cleanup
- `scripts/delete_youtube_videos.py` — dry-run-by-default YouTube cleanup helper (backs up metadata before deleting)
- `scripts/encode_secret.py` — base64 helper for GitHub Secrets (e.g. `cookies.txt`)
- `.github/workflows/auto_clip_and_schedule.yml` — 24/7 cron watcher (every 30 min) + manual form (works from mobile!)
- `.github/workflows/drive_queue_publisher.yml` — 24/7 Drive `ready/` → YouTube 3/day publisher
- `colab/Colab_AutoClipper.ipynb` — Google Colab runner (renders straight into Drive `ready/` with zero laptop!)

## One-Time Setup (When You're Ready With Your Keys)

### 1. Google Cloud Project (Free)
1. Create a project in Google Cloud Console.
2. Enable **Google Drive API** and **YouTube Data API v3**.
3. Configure **OAuth consent screen** (publish it out of *Testing* mode so your refresh token doesn't expire every 7 days!).
4. Create an **OAuth Client ID → Desktop app**, download JSON, and save it here as `credentials.json`.
5. Run once:
   ```powershell
   pip install -r requirements.txt
   python scripts/setup_auth.py
   ```
   This creates `token.json` and `token.b64` (gitignored). Re-run this once and update `GOOGLE_TOKEN_B64` if you need to delete/schedule videos: the full `youtube` manage scope is required.

### 2. Google Drive Folder
Create a folder in Google Drive (e.g. `MrBeast Shorts`). Copy its **Folder ID** from the URL:
`https://drive.google.com/drive/folders/<DRIVE_FOLDER_ID>`

### 3. Push to a **Private** GitHub Repo & Add Secrets
Create a **private** repository on GitHub, push this folder, then go to **Settings → Secrets and variables → Actions** and add:

| Secret | Required? | Description |
|---|---|---|
| `DRIVE_FOLDER_ID` | Yes (for Drive) | Your target Google Drive folder ID |
| `GOOGLE_TOKEN_B64` | Yes (for Drive/YT) | Contents of `token.b64` from `setup_auth.py` |
| `GEMINI_API_KEY` | Recommended | Free/paid Gemini API key for smarter viral hooks & titles |
| `YT_COOKIES_B64` | Recommended on cloud | `python scripts/encode_secret.py cookies.txt` (use a **burner** Google account only!) |
| `PROXY_URL` | Optional | Residential proxy URL if YouTube blocks GitHub/Azure IPs |
| `TELEGRAM_BOT_TOKEN` | Optional | Bot token for instant Telegram notifications |
| `TELEGRAM_CHAT_ID` | Optional | Your Telegram chat ID |

*(Never commit `.env`, `credentials.json`, `token.json`, `token.b64`, or `cookies.txt`.)*

### 4. Using Google Colab + GitHub Together (Zero-Block 24/7 Combo)
- Upload this folder to `/MyDrive/yt-clip-automation` and open `colab/Colab_AutoClipper.ipynb` in Google Colab.
- Run it to render a batch of clips (e.g. 6–12 Shorts) directly into `Drive/ready/`.
- GitHub Actions (`drive_queue_publisher.yml`) automatically picks **3 clips/day** from `Drive/ready/`, schedules them on YouTube at peak slots, and moves them to `Drive/posted/`.

## Important Realities
- **Datacenter IP blocks:** GitHub Actions and Colab run on cloud IPs, so YouTube sometimes asks `yt-dlp` to confirm you're not a bot. Use a **burner** `cookies.txt` (`YT_COOKIES_B64`) or `PROXY_URL` when running in the cloud — never use your main channel's cookies.
- **Cloud without YouTube calls:** If cookies/proxy still get blocked, run `python -m src.pipeline --mode cache-drive --urls-file urls.txt` locally (or in Colab) to park the source in `Drive/03_Source_Cache/`, then dispatch the workflow with `mode=cloud-batch` and `video_url=<YouTube ID/URL>` so the runner clips only from Drive.
- **No guaranteed virality:** This optimizes hook pacing, dynamic `30s–58s` retention lengths, promo filtering, square framing, `-14 LUFS` audio, SEO metadata, and peak posting slots — actual reach depends on YouTube's audience response and cannot be guaranteed.
- **Permanent YouTube cleanup:** Run `python scripts/delete_youtube_videos.py --scope all` to preview, then add `--yes` to delete. A timestamped metadata backup is written to `state/` first.
- **YouTube Monetization (Reused Content):** Pure un-commentated clips of MrBeast videos can still be rejected from AdSense under YouTube's Reused Content policy even if fan clips are tolerated.
