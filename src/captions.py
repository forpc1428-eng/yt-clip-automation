"""Generate premium minimalist editorial ASS captions + first-3-second hook overlay.

Designed for high-res square/vertical Shorts (base width 1440):
- Clean bold sans-serif typography (no garish cartoon black outlines or rainbow spam)
- Subtle translucent dark slate pill backing for crystal legibility on any bright/dark scene
- Warm gold (#FFD166) active-word highlight (calm, high-end editorial look)
- Sleek upper-center hook pill fading smoothly in/out during the first ~2.9 seconds
"""
import re
from pathlib import Path


def _hex_to_ass_bgr(hex_color: str, alpha: str = "00") -> str:
    h = hex_color.strip().lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    rr, gg, bb = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha}{bb}{gg}{rr}".upper()


def _fmt_ass_time(sec: float) -> str:
    sec = max(0.0, sec)
    hh = int(sec // 3600)
    mm = int((sec % 3600) // 60)
    ss = sec % 60
    return f"{hh}:{mm:02d}:{ss:05.2f}"


def _escape_ass(text: str) -> str:
    return (
        text.replace("\\", "")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\n", " ")
        .strip()
    )


def build_premium_ass(
    out_ass_path: Path,
    words: list[dict],
    clip_start: float,
    clip_end: float,
    cfg: dict,
    hook_text: str = "",
    play_res_x: int = 1440,
    play_res_y: int = 1440,
    captions_enabled: bool = True,
    hook_enabled: bool = True,
) -> Path | None:
    """Create an .ass subtitle file for the clip window, or return None if nothing to draw."""
    cap_cfg = cfg.get("captions", {})
    accent = _hex_to_ass_bgr(cap_cfg.get("accent_hex", "#FFD166"), "00")
    white = _hex_to_ass_bgr(cap_cfg.get("text_hex", "#FFFFFF"), "00")
    # BorderStyle=3 uses OutlineColour as solid/translucent pill box background
    pill_bg = "&H66101218"
    hook_bg = "&H550B0D12"
    wpl = max(2, min(6, int(cap_cfg.get("words_per_line", 4))))
    hook_dur = min(3.2, max(1.5, float(cap_cfg.get("hook_duration_seconds", 2.9))))

    # Scale font sizes by output width (design base: 1440px). Works for 1:1 and 9:16 alike.
    scale = play_res_x / 1440.0
    cap_font = int(round(78 * scale))
    hook_font = int(round(68 * scale))
    cap_margin_v = int(round(520 * scale))  # Safely above YouTube Shorts UI & buttons
    hook_margin_v = int(round(310 * scale))  # Clean upper-third scroll-stopper

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_res_x}
PlayResY: {play_res_y}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Editorial,DejaVu Sans,{cap_font},{white},{accent},{pill_bg},&H80000000,-1,0,0,0,100,100,1.2,0,3,16,0,2,90,90,{cap_margin_v},1
Style: HookPill,DejaVu Sans,{hook_font},{white},{accent},{hook_bg},&H80000000,-1,0,0,0,100,100,1.6,0,3,22,0,8,90,90,{hook_margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []

    # 1. Sleek first-3-second hook overlay (scroll-stopper)
    clean_hook = _escape_ass(hook_text)
    if hook_enabled and clean_hook:
        # Shorten cleanly to max 7 words for instant readability
        htoks = clean_hook.split()[:7]
        hook_line = " ".join(htoks).upper()
        # Subtle fade-in (160ms) and fade-out (320ms)
        txt = f"{{\\fad(160,320)\\c{accent}}}{hook_line}"
        events.append(f"Dialogue: 2,{_fmt_ass_time(0.05)},{_fmt_ass_time(hook_dur)},HookPill,,0,0,0,,{txt}")

    # 2. Premium word-highlighted editorial captions (only clean short chunks)
    if captions_enabled and words:
        clip_words = []
        for w in words:
            if w["end"] <= clip_start or w["start"] >= clip_end:
                continue
            rel_s = max(0.0, w["start"] - clip_start)
            rel_e = min(clip_end - clip_start, w["end"] - clip_start)
            tok = _escape_ass(w["word"])
            if not tok or rel_e - rel_s < 0.04:
                continue
            # Strip YouTube auto-caption speaker-change markers and sound tags
            if re.fullmatch(r"[>»<]+", tok) or re.fullmatch(r"\[.*\]|\(.*\)", tok):
                continue
            tok = re.sub(r"^[>»]+|[<«]+$", "", tok).strip()
            if not tok:
                continue
            clip_words.append({"start": rel_s, "end": rel_e, "word": tok})

        # Group into crisp 3-4 word lines, splitting on natural pauses (>0.45s) or punctuation
        groups: list[list[dict]] = []
        cur: list[dict] = []
        for w in clip_words:
            if cur:
                pause = w["start"] - cur[-1]["end"]
                prev_end_punct = cur[-1]["word"].endswith((".", "!", "?"))
                if len(cur) >= wpl or pause > 0.45 or prev_end_punct:
                    groups.append(cur)
                    cur = []
            cur.append(w)
        if cur:
            groups.append(cur)

        # Emit subtle active-word highlight events (only active word turns warm gold)
        for grp in groups:
            for active_i, active_w in enumerate(grp):
                ev_s = active_w["start"]
                # Hold line cleanly until next word or brief tail on last word
                if active_i + 1 < len(grp):
                    ev_e = max(ev_s + 0.06, grp[active_i + 1]["start"])
                else:
                    ev_e = max(ev_s + 0.14, min(clip_end - clip_start, active_w["end"] + 0.18))

                parts = []
                for j, w in enumerate(grp):
                    disp = w["word"].upper()
                    if j == active_i:
                        parts.append(f"{{\\c{accent}}}{disp}{{\\c{white}}}")
                    else:
                        parts.append(disp)
                line_text = " ".join(parts)
                events.append(f"Dialogue: 1,{_fmt_ass_time(ev_s)},{_fmt_ass_time(ev_e)},Editorial,,0,0,0,,{line_text}")

    if not events:
        return None

    out_ass_path.parent.mkdir(parents=True, exist_ok=True)
    out_ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_ass_path
