"""Self-healing multi-key Gemini AI router & live model health prober.

Supports:
- Single `GEMINI_API_KEY` or multi-key `GEMINI_KEYS` (comma/newline separated)
- Automatic discovery & live probing of working Gemini Flash models
- Persists fastest healthy models into `state/model_health.json`
- Automatically skips retired 404 models and rotates keys/models on 429 quota errors
"""
import argparse
import json
import os
import re
import time
from pathlib import Path

from .utils import ROOT_DIR, load_config, utc_now

HEALTH_PATH = ROOT_DIR / "state" / "model_health.json"

SKIP_KEYWORDS = (
    "tts", "image", "audio", "embedding", "live", "computer",
    "robotics", "veo", "imagen", "nano-banana", "transcribe", "decision",
)


def get_gemini_keys() -> list[str]:
    """Collect deduplicated Gemini keys from GEMINI_KEYS and GEMINI_API_KEY."""
    raw_items = []
    multi = os.getenv("GEMINI_KEYS", "").strip()
    if multi:
        raw_items.extend(re.split(r"[\s,;]+", multi))
    single = os.getenv("GEMINI_API_KEY", "").strip()
    if single:
        raw_items.append(single)
    keys = []
    for k in raw_items:
        kk = k.strip()
        if kk and kk not in keys:
            keys.append(kk)
    return keys


def load_model_health() -> dict:
    if not HEALTH_PATH.exists():
        return {"updated_at_utc": None, "healthy_models": [], "results": []}
    try:
        return json.loads(HEALTH_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"updated_at_utc": None, "healthy_models": [], "results": []}


def save_model_health(data: dict) -> None:
    HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    HEALTH_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def get_ranked_models(cfg: dict) -> list[str]:
    """Return healthy probed models first, followed by config fallback models."""
    health = load_model_health()
    gem_cfg = cfg.get("gemini", {})
    base = [gem_cfg.get("model", "gemini-flash-latest")] + list(gem_cfg.get("fallback_models") or [])
    ranked = []
    for m in list(health.get("healthy_models") or []) + base:
        if m and m not in ranked:
            ranked.append(m)
    return ranked


def probe_all_models(cfg: dict | None = None) -> dict:
    """Probe Gemini keys & candidate models, saving fastest healthy list to state/model_health.json."""
    cfg = cfg or load_config()
    keys = get_gemini_keys()
    report = {
        "updated_at_utc": utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "keys_configured": len(keys),
        "healthy_models": [],
        "results": [],
    }
    if not keys:
        save_model_health(report)
        print("[model_router] No GEMINI_API_KEY / GEMINI_KEYS configured.")
        return report

    from google import genai
    from google.genai import types

    candidates = get_ranked_models(cfg)
    # Also try discovering any brand-new flash-latest models dynamically
    try:
        c0 = genai.Client(api_key=keys[0], http_options=types.HttpOptions(timeout=12000))
        discovered = []
        for m in c0.models.list():
            name = (m.name or "").replace("models/", "")
            low = name.lower()
            if "gemini" in low and "flash" in low and not any(x in low for x in SKIP_KEYWORDS):
                discovered.append(name)
        for d in discovered:
            if d not in candidates and ("latest" in d or "3." in d):
                candidates.append(d)
    except Exception as exc:
        print(f"[model_router] Model list skipped: {str(exc)[:120]}")

    # Probe up to 8 best candidates with hard 12s timeout
    healthy_timed = []
    for model_name in candidates[:8]:
        ok = False
        err_msg = ""
        best_ms = None
        for ki, key in enumerate(keys):
            t0 = time.monotonic()
            try:
                client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=12000))
                resp = client.models.generate_content(
                    model=model_name,
                    contents="Reply with OK",
                    config=types.GenerateContentConfig(temperature=0.0, max_output_tokens=8),
                )
                ms = int((time.monotonic() - t0) * 1000)
                if (resp.text or "").strip():
                    ok = True
                    best_ms = ms
                    print(f"[OK ] {model_name} (key #{ki+1}, {ms}ms)")
                    break
            except Exception as exc:
                ms = int((time.monotonic() - t0) * 1000)
                err_msg = str(exc)[:160]
                if "404" in err_msg or "not found" in err_msg.lower() or "no longer available" in err_msg.lower():
                    print(f"[404] {model_name} retired/unavailable")
                    break
                print(f"[ERR] {model_name} (key #{ki+1}, {ms}ms): {err_msg[:90]}")

        report["results"].append({
            "model": model_name,
            "ok": ok,
            "latency_ms": best_ms,
            "error": "" if ok else err_msg,
        })
        if ok:
            healthy_timed.append((best_ms or 9999, model_name))

    healthy_timed.sort(key=lambda x: x[0])
    report["healthy_models"] = [m for _, m in healthy_timed]
    save_model_health(report)
    print(f"[model_router] Healthy models ({len(report['healthy_models'])}): {report['healthy_models']}")
    return report


def generate_json_with_router(prompt: str, cfg: dict, temperature: float = 0.35) -> tuple[object | None, str | None]:
    """Generate JSON using healthy model chain across all configured Gemini keys."""
    keys = get_gemini_keys()
    if not keys:
        return None, None

    from google import genai
    from google.genai import types

    models = get_ranked_models(cfg)
    retired = set()
    last_err = None

    for model_name in models:
        if model_name in retired:
            continue
        for ki, key in enumerate(keys):
            try:
                client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=30000))
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=temperature,
                    ),
                )
                data = json.loads((resp.text or "").strip())
                print(f"      [router] Used {model_name} (key #{ki+1})")
                return data, model_name
            except Exception as exc:
                last_err = exc
                low = str(exc).lower()
                if "404" in low or "not found" in low or "no longer available" in low:
                    retired.add(model_name)
                    print(f"      [router] Skipping retired model {model_name}")
                    break
                print(f"      [router] {model_name} key #{ki+1} hit error ({str(exc)[:90]}); rotating...")
                continue

    if last_err:
        print(f"      [router] All Gemini keys/models exhausted ({str(last_err)[:120]})")
    return None, None


def main() -> None:
    p = argparse.ArgumentParser(description="Probe Gemini models & update state/model_health.json")
    p.add_argument("--probe", action="store_true", help="Run live health probe")
    args = p.parse_args()
    if args.probe:
        probe_all_models()
    else:
        print(json.dumps(load_model_health(), indent=2))


if __name__ == "__main__":
    main()
