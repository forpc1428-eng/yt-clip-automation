import json
import os
import re
import subprocess
from pathlib import Path

import numpy as np

from .model_router import generate_json_with_router, get_gemini_keys
from .utils import get_ffmpeg_exe, slugify

PROMO_PATTERNS = re.compile(
    r"\b(sponsor|prime video|streaming right now|subscribe|merch|shopmrbeast|"
    r"feastables|beast games|click the link|link in the description|download .* app|"
    r"type mrbeast|watch episode|trailer|shopify|honey|nordvpn|expressvpn)\b",
    re.IGNORECASE,
)

HYPE_PATTERNS = re.compile(
    r"\b(no+|yes+|oh+|whoa+|what|insane|crazy|wait|stop|watch out|let's go+|"
    r"oh my god|million|thousand|eliminated|winner|won|did it|missed|hit|"
    r"clutch|shell|boom|explode|blew up|dead|imposter|secret|twist|final|last)\b",
    re.IGNORECASE,
)

# Valid high-performing YouTube Category IDs
VALID_CATEGORIES = {"17", "20", "22", "23", "24", "28"}  # Sports, Gaming, People, Comedy, Entertainment, Sci&Tech


def compute_audio_energy_per_sec(audio_path: Path | None) -> np.ndarray:
    """Compute normalized RMS audio loudness curve at 1-second resolution using FFmpeg."""
    if not audio_path or not audio_path.exists():
        return np.array([], dtype=np.float32)

    sr = 8000
    cmd = [
        get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
        "-i", str(audio_path),
        "-ac", "1", "-ar", str(sr),
        "-f", "s16le", "-",
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not res.stdout:
        return np.array([], dtype=np.float32)

    pcm = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    n_sec = len(pcm) // sr
    if n_sec <= 0:
        return np.array([], dtype=np.float32)
    chunks = pcm[: n_sec * sr].reshape(n_sec, sr)
    rms = np.sqrt(np.mean(chunks ** 2, axis=1))
    p95 = float(np.percentile(rms, 95)) or 1.0
    return np.clip(rms / p95, 0.0, 1.5).astype(np.float32)


def _format_transcript(entries: list[dict], max_chars: int = 32000) -> str:
    lines = []
    total = 0
    for e in entries:
        line = f"[{e['start']:.1f}s] {e['text']}"
        if total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def _guess_category(video_title: str, default_cat: str = "24") -> str:
    t = video_title.lower()
    if any(k in t for k in ("minecraft", "fortnite", "mario", "roblox", "gta", "video game", "cod", "call of duty", "among us")):
        return "20"  # Gaming
    if any(k in t for k in ("athlete", "soccer", "football", "basketball", "race", "olympic", "boxing")):
        return "17"  # Sports
    if any(k in t for k in ("robot", "ai ", "tech", "iphone", "experiment", "science")):
        return "28"  # Science & Technology
    return default_cat


_NICHE_HASHTAGS = {
    "20": "Gaming",
    "17": "Sports",
    "22": "PeopleAndBlogs",
    "23": "Comedy",
    "24": "Entertainment",
    "28": "ScienceAndTech",
}


def _topic_hashtags(title: str, category_id: str) -> list[str]:
    """Build a few specific hashtags from the clip topic when Gemini is unavailable."""
    words = [w for w in re.findall(r"[A-Za-z0-9]+", str(title)) if len(w) >= 4]
    seen: set[str] = {"shorts"}
    out = ["#Shorts"]
    for w in words:
        if w.lower() in seen:
            continue
        seen.add(w.lower())
        out.append(f"#{w}")
        if len(out) >= 4:
            break
    niche = _NICHE_HASHTAGS.get(str(category_id), "Entertainment")
    if niche.lower() not in seen:
        out.append(f"#{niche}")
    return out[:5]


def _clean_hook(text: str, fallback: str) -> str:
    s = re.sub(r"[^A-Za-z0-9$!?&' -]+", "", str(text or "")).strip()
    words = s.split()[:6]
    if len(words) >= 2:
        return " ".join(words)
    return fallback


def _enforce_bounds(
    clips: list[dict],
    duration: float,
    min_sec: float,
    max_sec: float,
    count: int,
    default_cat: str = "24",
    excluded_ranges: list[tuple[float, float]] | None = None,
) -> list[dict]:
    """Guarantee every clip strictly obeys min_sec <= length <= max_sec and never overlaps."""
    excluded = list(excluded_ranges or [])
    valid = []
    for c in clips:
        try:
            start = max(0.0, float(c["start"]))
            end = float(c["end"])
        except (KeyError, ValueError, TypeError):
            continue
        if duration > 0:
            end = min(duration - 0.2, end)
        length = end - start
        if length < min_sec:
            end = start + min_sec
            if duration > 0 and end > duration - 0.2:
                end = duration - 0.2
                start = max(0.0, end - min_sec)
        elif length > max_sec:
            end = start + max_sec
        if (end - start) < max(3.5, min_sec - 0.5) or (end - start) >= 59.5:
            continue

        if any(not (end <= v["start"] + 1.0 or start >= v["end"] - 1.0) for v in valid):
            continue
        if any(not (end <= ex_s + 2.0 or start >= ex_e - 2.0) for ex_s, ex_e in excluded):
            continue

        title = str(c.get("title") or "Wait For The Ending").strip()
        hook = _clean_hook(c.get("hook_text"), "WAIT FOR THE END")
        desc = str(c.get("description") or "").strip()
        tags = c.get("tags") or ["Shorts", "Entertainment", "Trending"]
        if not isinstance(tags, list):
            tags = [str(tags)]
        tags = [re.sub(r"[^A-Za-z0-9]", "", str(t)) for t in tags if str(t).strip()][:12]
        cat = str(c.get("category_id") or default_cat).strip()
        if cat not in VALID_CATEGORIES:
            cat = default_cat

        # 3-5 specific hashtags. #Shorts is the only guaranteed one; the rest
        # come from the clip topic instead of hard-coded channel spam.
        raw_hashtags = c.get("hashtags") or tags[:4]
        if not isinstance(raw_hashtags, list):
            raw_hashtags = [str(raw_hashtags)]
        hashtags: list[str] = []
        for h in ["Shorts"] + [str(x) for x in raw_hashtags]:
            clean = re.sub(r"[^A-Za-z0-9]", "", h)
            if not clean or len(clean) > 30:
                continue
            tag = f"#{clean}"
            if tag.lower() not in {x.lower() for x in hashtags}:
                hashtags.append(tag)
        hashtags = hashtags[:5]

        valid.append({
            "start": round(start, 2),
            "end": round(end, 2),
            "duration": round(end - start, 2),
            "hook_score": float(c.get("hook_score") or 8.0),
            "hook_text": hook,
            "title": title,
            "slug": slugify(title, 36),
            "description": desc,
            "tags": tags,
            "hashtags": hashtags,
            "category_id": cat,
            "reason": str(c.get("reason") or ""),
        })
        if len(valid) >= count:
            break
    return valid


def _pick_with_gemini(
    video_meta: dict,
    entries: list[dict],
    energy: np.ndarray,
    cfg: dict,
    count: int,
    min_sec: float,
    max_sec: float,
    excluded_ranges: list[tuple[float, float]] | None = None,
) -> tuple[list[dict] | None, str | None]:
    if not get_gemini_keys() or not entries:
        return None, None

    ideal_min = cfg["clips"].get("ideal_min_seconds", 34)
    ideal_max = cfg["clips"].get("ideal_max_seconds", 52)
    default_cat = str(cfg["youtube"].get("category_id", "24"))

    top_peaks = []
    if len(energy) > 10:
        for idx in np.argsort(energy)[::-1]:
            if len(top_peaks) >= 14:
                break
            if all(abs(int(idx) - p) >= 20 for p in top_peaks):
                top_peaks.append(int(idx))
    peaks_str = ", ".join(f"{p}s" for p in sorted(top_peaks)) or "none"

    excl_txt = ", ".join(f"{s:.0f}s-{e:.0f}s" for s, e in (excluded_ranges or [])) or "none"

    prompt = f"""You are a top 0.1% viral YouTube Shorts producer optimizing for swipe-away prevention (first 3 seconds), average percentage viewed (>100% loopability), comments, and shares.

Video title: "{video_meta['title']}"
Total duration: {video_meta['duration']:.1f}s
Loudness/reaction peaks (seconds): {peaks_str}
Already-clipped time ranges (MUST AVOID completely): {excl_txt}

Pick the {count} BEST self-contained, premium viral Shorts moments from the transcript below.

Strict rules:
1. EVERY clip length MUST be strictly between {min_sec}s and {max_sec}s (NEVER < {min_sec}s, NEVER >= 59s). Ideal sweet spot: {ideal_min}s–{ideal_max}s.
2. FIRST 3 SECONDS MUST HOOK IMMEDIATELY — start right at action, high stakes, conflict, or a shock line. Zero slow greetings or filler.
3. End right on the payoff/reaction/twist so viewers rewatch or comment.
4. NEVER pick sponsor reads, ads, Beast Games promos, Prime Video plugs, merch, or "click the link / subscribe" segments.
5. Clips must NOT overlap and should come from distinct highlights across the video.
6. Apply 2026 Shorts SEO rules (title/description matter for search; hashtags are secondary):
   - `hook_text`: ultra-punchy 3-5 word scroll-stopper shown cleanly at top for first 2.9s.
   - `title`: 40-60 characters, lead with the searchable subject/topic in the first 3-4 words, then a truthful payoff. No vague "wait for it", no #Shorts in the title.
   - `description`: 1-2 natural sentences using the main keyword/topic a viewer would search, then 1 short genuine question that sparks comments. Do NOT stuff keywords.
   - `hashtags`: 3-5 specific tags that describe THIS clip (e.g. "Shorts", topic, niche). No # symbols in the JSON values. Avoid generic #viral/#fyp unless truly relevant. YouTube shows up to 3 from the description.
   - `tags`: 6-10 contextual keywords (no # symbols); tags are a minor signal, so prioritize the title and description.
   - `category_id`: best YouTube category ID from ["24" Entertainment, "20" Gaming, "17" Sports, "22" People & Blogs, "23" Comedy, "28" Science & Tech]

Respond with ONLY a JSON array of objects with keys:
start, end, hook_score (1-10), hook_text, title, description, hashtags, tags, category_id, reason.

Transcript:
{_format_transcript(entries)}
"""

    data, used_model = generate_json_with_router(prompt, cfg, temperature=0.35)
    if data is None:
        return None, None
    if isinstance(data, dict) and "clips" in data:
        data = data["clips"]
    if not isinstance(data, list):
        return None, None
    data.sort(key=lambda x: float(x.get("hook_score") or 0), reverse=True)
    bounded = _enforce_bounds(data, video_meta["duration"], min_sec, max_sec, count, default_cat=default_cat, excluded_ranges=excluded_ranges)
    return (bounded, used_model) if bounded else (None, None)


def _pick_with_rules(
    video_meta: dict,
    entries: list[dict],
    energy: np.ndarray,
    cfg: dict,
    count: int,
    min_sec: float,
    max_sec: float,
    excluded_ranges: list[tuple[float, float]] | None = None,
) -> list[dict]:
    """Zero-key retention scorer using audio energy peaks + hook cues + heatmap."""
    duration = float(video_meta.get("duration") or (entries[-1]["end"] if entries else 120.0))
    ideal_min = float(cfg["clips"].get("ideal_min_seconds", 34))
    ideal_max = float(cfg["clips"].get("ideal_max_seconds", 52))
    target_len = min(max_sec, max(min_sec, (ideal_min + ideal_max) / 2.0))
    default_cat = _guess_category(video_meta["title"], str(cfg["youtube"].get("category_id", "24")))

    n = max(1, int(duration))
    scores = np.zeros(n, dtype=np.float32)

    if len(energy) > 0:
        m = min(n, len(energy))
        scores[:m] += energy[:m] * 2.4

    for h in video_meta.get("heatmap") or []:
        a = max(0, int(h["start_time"]))
        b = min(n, int(h["end_time"]) + 1)
        scores[a:b] += float(h.get("value", 0)) * 4.2

    promo_mask = np.zeros(n, dtype=bool)
    for e in entries:
        sec = min(n - 1, max(0, int(e["start"])))
        txt = e["text"]
        if PROMO_PATTERNS.search(txt):
            lo, hi = max(0, sec - 3), min(n, sec + 10)
            promo_mask[lo:hi] = True
            scores[lo:hi] -= 10.0
            continue
        scores[sec] += len(HYPE_PATTERNS.findall(txt)) * 0.8 + min(txt.count("!") + txt.count("?"), 3) * 0.55

    win = max(int(min_sec), min(int(max_sec), int(round(target_len))))
    if n <= win:
        base_title = re.sub(r"\s+", " ", str(video_meta.get("title") or "Viral moment")).strip()[:58]
        return _enforce_bounds([{
            "start": 0.0,
            "end": min(max_sec, duration),
            "hook_score": 7.0,
            "hook_text": "WAIT FOR THE END",
            "title": base_title,
            "description": (
                f"{base_title} — the full moment in one Short. "
                "Would you have made the same choice?"
            ),
            "tags": ["Shorts", "Challenge", "Entertainment", "Viral", "Trending"],
            "hashtags": _topic_hashtags(base_title, default_cat),
            "category_id": default_cat,
            "reason": "full short video",
        }], duration, min_sec, max_sec, count, default_cat=default_cat)

    kernel = np.ones(win, dtype=np.float32) / win
    win_scores = np.convolve(scores, kernel, mode="valid")
    if n > 180:
        win_scores[:12] -= 2.5
        if len(win_scores) > 25:
            win_scores[-25:] -= 4.0

    # Extra boost for windows whose FIRST 4 seconds already have high energy/hype (strong hook!)
    for s_idx in range(len(win_scores)):
        hook_boost = float(scores[s_idx : s_idx + 4].mean()) * 0.55
        win_scores[s_idx] += hook_boost

    candidates = []
    for s_idx in np.argsort(win_scores)[::-1]:
        start = float(s_idx)
        end = start + win
        if promo_mask[s_idx : s_idx + win].mean() > 0.12:
            continue
        if entries:
            near_starts = [e["start"] for e in entries if start - 2.0 <= e["start"] <= start + 2.0]
            if near_starts:
                start = max(0.0, min(near_starts))
                end = min(duration - 0.2, start + win)

        snippet = [e["text"] for e in entries if start <= e["start"] <= end]
        def _title_quality(t: str) -> float:
            cleaned = re.sub(r"[^A-Za-z0-9$ ]+", " ", t)
            toks = [w for w in cleaned.split() if len(w) > 1]
            uniq = len({w.lower() for w in toks})
            if uniq < 4 or len(t.strip()) < 16:
                return -1.0
            return uniq * 0.6 + len(HYPE_PATTERNS.findall(t)) * 1.1 + min(t.count("!"), 2) * 0.4
        best_line = max(snippet, key=_title_quality, default="")
        base_title = re.sub(r"\s+", " ", best_line).strip(" .,!?\t\r\n")
        base_title = re.sub(r"[<>]", "", base_title)
        if _title_quality(best_line) >= 3.0 and 16 <= len(base_title) <= 56:
            title = base_title
        else:
            short_src = re.sub(r"[<>|]+", " ", video_meta["title"]).strip()
            short_src = re.sub(r"\s+", " ", short_src)[:34].strip(" -!")
            angles = [
                f"Craziest Moment: {short_src}",
                f"Nobody Expected This in {short_src}",
                f"The Insane Twist in {short_src}",
                f"How Did They Pull This Off? {short_src}",
                f"Unreal Ending in {short_src}",
                f"Biggest Shock in {short_src}",
            ]
            title = angles[len(candidates) % len(angles)][:60].strip()
        hook_words = [w for w in re.sub(r"[^A-Za-z0-9$ ]+", "", title).split() if w][:5]
        hook_line = " ".join(hook_words).upper() if len(hook_words) >= 2 else "WAIT FOR THE END"

        candidates.append({
            "start": start,
            "end": end,
            "hook_score": round(float(min(9.9, max(5.0, 6.0 + win_scores[s_idx] * 0.7))), 1),
            "hook_text": hook_line,
            "title": title,
            "description": (
                f"{title}: the key moment from {video_meta['title']}, "
                "with the payoff in this Short. Would you have done the same?"
            ),
            "tags": ["Shorts", "Challenge", "Entertainment", "Viral", "Trending", "Highlights"],
            "hashtags": _topic_hashtags(title, default_cat),
            "category_id": default_cat,
            "reason": "peak audio + strong 3s hook score",
        })
        if len(candidates) >= count * 4:
            break

    return _enforce_bounds(candidates, duration, min_sec, max_sec, count, default_cat=default_cat, excluded_ranges=excluded_ranges)


def _pick_local_with_gemini_audio(
    video_title: str,
    duration: float,
    audio_path: Path,
    cfg: dict,
    count: int,
    min_sec: float,
    max_sec: float,
    excluded_ranges: list[tuple[float, float]] | None = None,
) -> tuple[list[dict] | None, str | None]:
    """Use Gemini multimodal audio understanding when clipping a local .mp4 without YouTube subs."""
    if not get_gemini_keys() or not audio_path.exists():
        return None, None
    try:
        from google import genai
        from google.genai import types
    except Exception:
        return None, None

    from .model_router import get_ranked_models
    keys = get_gemini_keys()
    models = get_ranked_models(cfg)
    ideal_min = cfg["clips"].get("ideal_min_seconds", 34)
    ideal_max = cfg["clips"].get("ideal_max_seconds", 52)
    default_cat = str(cfg["youtube"].get("category_id", "24"))
    excl_txt = ", ".join(f"{s:.0f}s-{e:.0f}s" for s, e in (excluded_ranges or [])) or "None"

    prompt = f"""Listen to this video audio ("{video_title}", duration {duration:.1f}s) and pick the {count} BEST self-contained Shorts moments.
Already-clipped time ranges (MUST AVOID completely): {excl_txt}
Rules:
1. Length strictly {min_sec}s–{max_sec}s (ideal {ideal_min}s–{ideal_max}s).
2. First 3s must hook immediately (instant action, shock, or conflict — zero slow intro); end on payoff/reaction.
3. Skip sponsors/ads/outros; no overlapping clips and NEVER overlap {excl_txt}.
4. Title: 40-60 chars, unique & scroll-stopping, searchable subject first, truthful payoff, no #Shorts or "| Highlight" in title.
 5. Description: 1-2 natural sentences with the main keyword/topic + 1 comment-sparking question.
 6. hashtags: 3-5 specific relevant tags (no # symbols in JSON values); tags: 6-10 contextual keywords.
 7. Return ONLY a JSON array of objects with: start, end, hook_score (1-10), hook_text (3-5 words), title, description, hashtags, tags, category_id, reason."""

    for m in models[:4]:
        for k in keys:
            try:
                client = genai.Client(api_key=k, http_options=types.HttpOptions(timeout=60000))
                uploaded = client.files.upload(file=str(audio_path))
                resp = client.models.generate_content(
                    model=m,
                    contents=[uploaded, prompt],
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.35),
                )
                data = json.loads((resp.text or "").strip())
                if isinstance(data, dict) and "clips" in data:
                    data = data["clips"]
                if isinstance(data, list):
                    data.sort(key=lambda x: float(x.get("hook_score") or 0), reverse=True)
                    bounded = _enforce_bounds(data, duration, min_sec, max_sec, count, default_cat=default_cat, excluded_ranges=excluded_ranges)
                    if bounded:
                        return bounded, m
            except Exception as exc:
                print(f"      [audio-gemini] {m} failed ({str(exc)[:90]})")
                continue
    return None, None


def select_best_clips(
    video_meta: dict,
    entries: list[dict],
    audio_path: Path | None,
    cfg: dict,
    count: int | None = None,
    min_sec: float | None = None,
    max_sec: float | None = None,
    excluded_ranges: list[tuple[float, float]] | None = None,
) -> tuple[list[dict], str]:
    clips_cfg = cfg["clips"]
    n_clips = int(count or clips_cfg["default_count"])
    mn = max(4.0, float(min_sec if min_sec is not None else clips_cfg["min_seconds"]))
    mx = min(58.5, float(max_sec if max_sec is not None else clips_cfg["max_seconds"]))
    if mn >= mx:
        mn = max(4.0, mx - 5.0)

    energy = compute_audio_energy_per_sec(audio_path)

    try:
        res = _pick_with_gemini(video_meta, entries, energy, cfg, n_clips, mn, mx, excluded_ranges=excluded_ranges)
        if res and res[0]:
            picked, used_model = res
            return picked, f"gemini:{used_model}"
        if not entries and audio_path is not None:
            res_a = _pick_local_with_gemini_audio(video_meta["title"], float(video_meta.get("duration") or 0), audio_path, cfg, n_clips, mn, mx, excluded_ranges=excluded_ranges)
            if res_a and res_a[0]:
                return res_a[0], f"gemini-audio:{res_a[1]}"
    except Exception as exc:
        print(f"[picker] Gemini failed ({exc}); falling back to audio+transcript scorer.")

    picked = _pick_with_rules(video_meta, entries, energy, cfg, n_clips, mn, mx, excluded_ranges=excluded_ranges)
    return picked, "rules+audio"
