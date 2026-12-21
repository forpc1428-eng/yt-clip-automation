import subprocess
from pathlib import Path

import cv2
import numpy as np

from .utils import get_ffmpeg_exe


def _load_cascades():
    cls = getattr(cv2, "CascadeClassifier", None)
    data_mod = getattr(cv2, "data", None)
    if cls is None or data_mod is None or not hasattr(data_mod, "haarcascades"):
        return None, None
    base = Path(data_mod.haarcascades)
    frontal = cls(str(base / "haarcascade_frontalface_default.xml"))
    profile = cls(str(base / "haarcascade_profileface.xml"))
    if frontal.empty():
        frontal = None
    if profile.empty():
        profile = None
    return frontal, profile


def _detect_cuts(frames_small: list[np.ndarray]) -> list[int]:
    """Detect hard camera cuts using HSV histogram correlation + pixel difference."""
    cuts = [0]
    prev_hist = None
    prev_gray = None
    min_gap = 8

    for i, f in enumerate(frames_small):
        hsv = cv2.cvtColor(f, cv2.COLOR_BGR2HSV)
        hist = cv2.calcHist([hsv], [0, 1], None, [24, 24], [0, 180, 0, 256])
        cv2.normalize(hist, hist)
        gray = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)

        if prev_hist is not None:
            corr = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL)
            diff = float(np.mean(cv2.absdiff(prev_gray, gray)))
            if (corr < 0.48 and diff > 22.0) or (corr < 0.25 and diff > 14.0):
                if i - cuts[-1] >= min_gap:
                    cuts.append(i)

        prev_hist = hist
        prev_gray = gray

    cuts.append(len(frames_small))
    return cuts


def _find_face_center_x(frame_bgr, frontal, profile, orig_w: int) -> float | None:
    if frontal is None and profile is None:
        return None
    h, w = frame_bgr.shape[:2]
    gray = cv2.equalizeHist(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY))
    min_sz = (int(h * 0.09), int(h * 0.09))

    faces = list(frontal.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=min_sz)) if frontal is not None else []
    if not faces and profile is not None:
        pf = profile.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=min_sz)
        faces = list(pf)
        if not faces:
            flipped = cv2.flip(gray, 1)
            pf_r = profile.detectMultiScale(flipped, scaleFactor=1.15, minNeighbors=5, minSize=min_sz)
            faces = [(w - x - fw, y, fw, fh) for (x, y, fw, fh) in pf_r]

    if not faces:
        return None

    best_score = -1.0
    best_cx = None
    for x, y, fw, fh in faces:
        cx = (x + fw / 2.0) / w
        cy = (y + fh / 2.0) / h
        if cy > 0.82:
            continue
        score = (fw * fh) * (1.0 - 0.35 * abs(cx - 0.5))
        if score > best_score:
            best_score = score
            best_cx = cx * orig_w
    return best_cx


def _find_face_center_y(frame_bgr, frontal, profile, orig_h: int) -> float | None:
    """Vertical counterpart: rotate CCW so image y becomes x, then reuse the face finder."""
    if frontal is None and profile is None:
        return None
    rot = cv2.rotate(frame_bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return _find_face_center_x(rot, frontal, profile, orig_h)


def _find_salient_x(frame_small, prev_small, orig_w: int) -> float:
    gray = cv2.cvtColor(frame_small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    energy = np.hypot(gx, gy)

    if prev_small is not None:
        pg = cv2.cvtColor(prev_small, cv2.COLOR_BGR2GRAY).astype(np.float32)
        energy = energy * 0.45 + np.abs(gray - pg) * 1.4

    h, w = energy.shape
    col = energy[int(h * 0.15):int(h * 0.85), :].mean(axis=0)
    col = np.convolve(col, np.ones(15) / 15.0, mode="same")
    xs = np.linspace(0, 1, w)
    bias = 1.0 - 0.35 * np.abs(xs - 0.5) * 2.0
    peak_idx = int(np.argmax(col * bias))
    return (peak_idx / float(w)) * orig_w


def _find_salient_y(frame_small, prev_small, orig_h: int) -> float:
    """Vertical counterpart of _find_salient_x for portrait sources."""
    rot = cv2.rotate(frame_small, cv2.ROTATE_90_COUNTERCLOCKWISE)
    prev_rot = cv2.rotate(prev_small, cv2.ROTATE_90_COUNTERCLOCKWISE) if prev_small is not None else None
    return _find_salient_x(rot, prev_rot, orig_h)


def _compute_crop_centers(cap, start_frame: int, end_frame: int, orig_w: int, orig_h: int, target_aspect: float):
    """Track the subject along the crop axis for any target aspect ratio (1:1, 9:16, ...)."""
    n = end_frame - start_frame
    src_aspect = orig_w / orig_h

    # Source already matches the target ratio: keep the whole frame.
    if abs(src_aspect - target_aspect) <= 0.02:
        return (
            np.full(n, orig_w / 2.0, dtype=np.float32),
            np.full(n, orig_h / 2.0, dtype=np.float32),
            orig_w, orig_h, [], n,
        )

    landscape = src_aspect > target_aspect
    if landscape:
        crop_w = int(round(orig_h * target_aspect))
        crop_h = orig_h
        axis_full, crop_len = orig_w, crop_w
    else:
        crop_w = orig_w
        crop_h = int(round(orig_w / target_aspect))
        axis_full, crop_len = orig_h, crop_h
    if crop_w % 2:
        crop_w -= 1
    if crop_h % 2:
        crop_h -= 1
    half = crop_len / 2.0
    min_c, max_c = half, axis_full - half
    if max_c < min_c:
        min_c = max_c = axis_full / 2.0

    frontal, profile = _load_cascades()
    frames_small = []
    face_samples: dict[int, float] = {}

    cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
    for i in range(n):
        ok, frame = cap.read()
        if not ok:
            break
        frames_small.append(cv2.resize(frame, (256, 144), interpolation=cv2.INTER_AREA))
        if i % 6 == 0:
            med = cv2.resize(frame, (480, 270), interpolation=cv2.INTER_AREA)
            if landscape:
                c = _find_face_center_x(med, frontal, profile, orig_w)
            else:
                c = _find_face_center_y(med, frontal, profile, orig_h)
            if c is not None:
                face_samples[i] = float(np.clip(c, min_c, max_c))

    actual_n = len(frames_small)
    cuts = _detect_cuts(frames_small)
    centers = np.full(actual_n, axis_full / 2.0, dtype=np.float32)
    shot_info = []

    for s_idx in range(len(cuts) - 1):
        a, b = cuts[s_idx], cuts[s_idx + 1]
        shot_faces = [(fi, face_samples[fi]) for fi in range(a, b) if fi in face_samples]

        if len(shot_faces) >= max(2, (b - a) // 18):
            xs = np.array([p[0] for p in shot_faces], dtype=np.float32)
            ys = np.array([p[1] for p in shot_faces], dtype=np.float32)
            if len(ys) >= 3:
                ymed = np.array([np.median(ys[max(0, k - 1):min(len(ys), k + 2)]) for k in range(len(ys))], dtype=np.float32)
                ys = ymed
            if np.ptp(ys) < axis_full * 0.12:
                centers[a:b] = float(np.clip(np.median(ys), min_c, max_c))
                mode = "face-static"
            else:
                interp = np.interp(np.arange(a, b), xs, ys)
                smoothed = np.empty_like(interp)
                smoothed[0] = interp[0]
                for k in range(1, len(interp)):
                    delta = interp[k] - smoothed[k - 1]
                    smoothed[k] = smoothed[k - 1] if abs(delta) < 10.0 else smoothed[k - 1] + 0.14 * delta
                centers[a:b] = np.clip(smoothed, min_c, max_c)
                mode = "face-track"
        else:
            sals = []
            for fi in range(a, b, max(1, (b - a) // 10)):
                prev = frames_small[fi - 1] if fi > a else None
                sal = (
                    _find_salient_x(frames_small[fi], prev, orig_w)
                    if landscape else _find_salient_y(frames_small[fi], prev, orig_h)
                )
                sals.append(sal)
            centers[a:b] = float(np.clip(np.median(sals) if sals else axis_full / 2.0, min_c, max_c))
            mode = "salient-static"

        shot_info.append({
            "shot": s_idx,
            "start_frame": a,
            "end_frame": b,
            "mode": mode,
            "center": round(float(np.median(centers[a:b])), 1),
        })

    return centers, crop_w, crop_h, shot_info, actual_n


def render_smart_short(
    video_src: Path,
    out_path: Path,
    start_sec: float,
    end_sec: float,
    cfg: dict,
    audio_src: Path | None = None,
    audio_start_sec: float | None = None,
    ass_path: Path | None = None,
) -> dict:
    """Render a strict square (default 1440x1440) Short with optional editorial captions & 3s hook."""
    clips_cfg = cfg["clips"]
    target_w = int(clips_cfg.get("target_width", 1440))
    target_h = int(clips_cfg.get("target_height", 1440))
    crf = str(clips_cfg.get("crf", 17))
    preset = str(clips_cfg.get("preset", "fast"))
    lufs = float(clips_cfg.get("audio_lufs", -14))
    audio_br = str(clips_cfg.get("audio_bitrate", "256k"))
    visual_polish = bool(clips_cfg.get("visual_polish", True))

    cap = cv2.VideoCapture(str(video_src))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video source: {video_src}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    orig_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    orig_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

    start_frame = max(0, int(round(start_sec * fps)))
    end_frame = min(total_frames, int(round(end_sec * fps)))
    duration = (end_frame - start_frame) / fps
    if duration < 3.5:
        cap.release()
        raise RuntimeError(f"Rendered clip too short ({duration:.2f}s)")

    centers, crop_w, crop_h, shot_info, actual_n = _compute_crop_centers(
        cap, start_frame, end_frame, orig_w, orig_h, target_w / target_h
    )
    source_is_landscape = orig_w / orig_h >= target_w / target_h

    out_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = out_path.with_suffix(".ffmpeg.log")

    a_src = str(audio_src) if audio_src and audio_src.exists() else str(video_src)
    a_ss = audio_start_sec if audio_start_sec is not None else start_sec
    fade_out_st = max(0.0, duration - 0.10)

    vf_parts = [f"scale={target_w}:{target_h}:flags=lanczos"]
    if visual_polish:
        vf_parts.append("eq=contrast=1.05:saturation=1.07,unsharp=5:5:0.7:5:5:0.0")
    run_cwd = None
    if ass_path and ass_path.exists():
        # Run FFmpeg with cwd=ass_path.parent so filename needs zero Windows drive-colon escaping
        run_cwd = str(ass_path.parent.resolve())
        safe_ass_name = ass_path.name.replace("'", "\\'")
        vf_parts.append(f"ass='{safe_ass_name}'")
    vf_chain = ",".join(vf_parts)

    cmd = [
        get_ffmpeg_exe(), "-y",
        "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "bgr24",
        "-s", f"{crop_w}x{crop_h}", "-r", f"{fps:.6f}", "-i", "-",
        "-ss", f"{a_ss:.3f}", "-t", f"{duration:.3f}", "-i", str(Path(a_src).resolve()),
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", vf_chain,
        "-af", f"loudnorm=I={lufs}:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.06,afade=t=out:st={fade_out_st:.3f}:d=0.10",
        "-c:v", "libx264", "-preset", preset, "-crf", crf, "-threads", "0",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
        "-c:a", "aac", "-b:a", audio_br, "-ar", "48000",
        "-movflags", "+faststart",
        "-shortest",
        str(out_path.resolve()),
    ]

    with log_path.open("w", encoding="utf-8", errors="ignore") as stderr_fp:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=stderr_fp, stdout=subprocess.DEVNULL, cwd=run_cwd)
        cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
        try:
            for i in range(actual_n):
                ok, frame = cap.read()
                if not ok:
                    break
                if source_is_landscape:
                    x0 = max(0, min(orig_w - crop_w, int(round(centers[i] - crop_w / 2.0))))
                    y0 = 0
                else:
                    x0 = 0
                    y0 = max(0, min(orig_h - crop_h, int(round(centers[i] - crop_h / 2.0))))
                cropped = np.ascontiguousarray(frame[y0:y0 + crop_h, x0:x0 + crop_w])
                proc.stdin.write(cropped.tobytes())
        finally:
            if proc.stdin:
                proc.stdin.close()
        rc = proc.wait()

    cap.release()
    if rc != 0:
        err = log_path.read_text(encoding="utf-8", errors="ignore")[-2000:]
        raise RuntimeError(f"FFmpeg failed ({rc}) for {out_path.name}:\n{err}")

    try:
        log_path.unlink()
    except OSError:
        pass

    return {
        "file": str(out_path),
        "duration": round(duration, 2),
        "width": target_w,
        "height": target_h,
        "fps": round(fps, 3),
        "shots": len(shot_info),
        "size_mb": round(out_path.stat().st_size / (1024 * 1024), 2),
        "source_resolution": f"{orig_w}x{orig_h}",
        "captions_burned": bool(ass_path and ass_path.exists()),
    }
