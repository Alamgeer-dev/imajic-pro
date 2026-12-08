import base64
import json
import os
import time
import urllib.error
import urllib.request
from io import BytesIO

from PIL import Image

PROVIDER = (os.environ.get("AI_ENHANCE_PROVIDER") or ("replicate" if os.environ.get("REPLICATE_API_TOKEN") else "")).lower().strip()
REPLICATE_API_TOKEN = os.environ.get("REPLICATE_API_TOKEN", "").strip()
# Model slugs (owner/name). Override via env vars if you want specific variants.
REPLICATE_REALESRGAN_MODEL = os.environ.get("REPLICATE_REALESRGAN_MODEL", "nightmareai/real-esrgan").strip()
REPLICATE_CODEFORMER_MODEL = os.environ.get("REPLICATE_CODEFORMER_MODEL", "sczhou/codeformer").strip()
REPLICATE_GFPGAN_MODEL = os.environ.get("REPLICATE_GFPGAN_MODEL", "tencentarc/gfpgan").strip()
REPLICATE_TIMEOUT = int(os.environ.get("AI_ENHANCE_TIMEOUT", "90"))

AI_MODELS = [
    {
        "id": "realesrgan",
        "name": "Real-ESRGAN (AI upscale, Remini-level detail)",
        "provider": "replicate",
        "task": "ai-upscale",
        "realtime": False,
        "configured": bool(REPLICATE_API_TOKEN),
    },
    {
        "id": "codeformer",
        "name": "CodeFormer (AI face restore)",
        "provider": "replicate",
        "task": "face-restore",
        "realtime": False,
        "configured": bool(REPLICATE_API_TOKEN),
    },
    {
        "id": "gfpgan",
        "name": "GFPGAN (AI face restore)",
        "provider": "replicate",
        "task": "face-restore",
        "realtime": False,
        "configured": bool(REPLICATE_API_TOKEN),
    },
]


def provider_status():
    configured = bool(PROVIDER == "replicate" and REPLICATE_API_TOKEN)
    return {
        "provider": PROVIDER or "replicate",
        "configured": configured,
        "models": AI_MODELS,
        "message": (
            "AI models ready (Replicate)." if configured
            else "Set REPLICATE_API_TOKEN in Vercel/Render environment variables to enable Real-ESRGAN + CodeFormer/GFPGAN."
        ),
    }


def _image_to_data_uri(img, max_dim=1536, quality=92):
    out = img.copy().convert("RGB")
    if max(out.size) > max_dim:
        out.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _fetch_image(url_or_data_uri):
    if not isinstance(url_or_data_uri, str):
        raise RuntimeError("AI model output was not an image URL.")
    if url_or_data_uri.startswith("data:"):
        _, b64 = url_or_data_uri.split(",", 1)
        return Image.open(BytesIO(base64.b64decode(b64))).convert("RGB")
    req = urllib.request.Request(url_or_data_uri, headers={"User-Agent": "imajic-pro/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return Image.open(BytesIO(resp.read())).convert("RGB")


def _replicate_request(model_slug, input_payload, progress=None, progress_base=10, progress_msg="Running AI model…"):
    if not REPLICATE_API_TOKEN:
        raise RuntimeError("AI provider not configured. Set REPLICATE_API_TOKEN.")
    url = f"https://api.replicate.com/v1/models/{model_slug}/predictions"
    body = json.dumps({"input": input_payload}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Authorization", f"Bearer {REPLICATE_API_TOKEN}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Prefer", "wait=60")
    try:
        with urllib.request.urlopen(req, timeout=REPLICATE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:700]
        raise RuntimeError(f"Replicate API error ({e.code}) for {model_slug}: {detail}")
    except Exception as e:
        raise RuntimeError(f"Replicate request failed for {model_slug}: {e}")

    status = data.get("status")
    get_url = (data.get("urls") or {}).get("get")
    started = time.time()
    while status in ("starting", "processing", "queued") and get_url and (time.time() - started) < REPLICATE_TIMEOUT:
        if progress:
            progress(min(progress_base + 10, 90), progress_msg)
        time.sleep(2)
        poll = urllib.request.Request(get_url, headers={"Authorization": f"Bearer {REPLICATE_API_TOKEN}"})
        with urllib.request.urlopen(poll, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        status = data.get("status")

    if status != "succeeded":
        err = data.get("error") or status or "unknown error"
        logs = (data.get("logs") or "")[-300:]
        msg = f"AI model failed ({model_slug}): {err}"
        if logs:
            msg += f" | {logs}"
        raise RuntimeError(msg)

    output = data.get("output")
    if isinstance(output, list):
        output = next((x for x in output if isinstance(x, str)), None)
    return _fetch_image(output), data


def enhance_with_ai(img, settings, progress=None):
    """Run Real-ESRGAN upscale and optional CodeFormer/GFPGAN face restore via API."""
    if PROVIDER != "replicate" or not REPLICATE_API_TOKEN:
        raise RuntimeError(
            "AI enhancement not configured. Add REPLICATE_API_TOKEN in environment (Vercel Project Settings > Environment Variables)."
        )

    mode = settings.get("mode", "4k")
    target = 3840 if mode == "4k" else 2048
    preset = settings.get("preset", "auto_retouch")
    face_restore = settings.get("face_restore")
    if face_restore is None:
        face_restore = False  # Real-ESRGAN only by default
    face_model = (settings.get("face_model") or "none").lower()

    current = img.convert("RGB")
    # For "full quality" keep original resolution when reasonable; cap extreme sizes for API safety.
    input_img = current.copy()
    max_in = int(os.environ.get("AI_MAX_INPUT", "4096"))
    if max(input_img.size) > max_in:
        input_img.thumbnail((max_in, max_in), Image.Resampling.LANCZOS)

    if progress:
        progress(8, "Uploading image to Real-ESRGAN (AI upscale)…")

    # Real-ESRGAN upscale (try common input schemas)
    upscaled = None
    errors = []
    for payload in (
        {"image": _image_to_data_uri(input_img), "scale": 4, "face_enhance": False},
        {"img": _image_to_data_uri(input_img), "scale": 4},
        {"image": _image_to_data_uri(input_img)},
    ):
        try:
            upscaled, _ = _replicate_request(
                REPLICATE_REALESRGAN_MODEL, payload, progress=progress, progress_base=15,
                progress_msg="Real-ESRGAN enhancing details…"
            )
            break
        except Exception as e:
            errors.append(str(e))
    if upscaled is None:
        raise RuntimeError("Real-ESRGAN failed. " + " | ".join(errors[-2:]))

    if progress:
        progress(62, "Real-ESRGAN upscale complete")
    result = upscaled

    # Face restore pass for portraits/selfies
    if face_restore:
        if progress:
            progress(72, f"Restoring faces with {face_model.upper()}…")
        model_slug = REPLICATE_GFPGAN_MODEL if face_model == "gfpgan" else REPLICATE_CODEFORMER_MODEL
        face_input = result.copy()
        if max(face_input.size) > 1536:
            face_input.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
        try:
            if face_model == "gfpgan":
                payloads = [
                    {"img": _image_to_data_uri(face_input), "version": "v1.4", "scale": 2},
                    {"image": _image_to_data_uri(face_input), "scale": 2},
                ]
            else:
                payloads = [
                    {
                        "image": _image_to_data_uri(face_input),
                        "codeformer_fidelity": 0.7,
                        "background_enhance": True,
                        "face_upsample": True,
                        "upscale": 2,
                    },
                    {"image": _image_to_data_uri(face_input), "fidelity": 0.7},
                    {"img": _image_to_data_uri(face_input)},
                ]
            restored = None
            for payload in payloads:
                try:
                    restored, _ = _replicate_request(
                        model_slug, payload, progress=progress, progress_base=78,
                        progress_msg=f"{face_model.upper()} restoring faces…"
                    )
                    break
                except Exception:
                    continue
            if restored is not None:
                result = restored
                if progress:
                    progress(92, "Face restoration complete")
            elif progress:
                progress(92, "Face restore unavailable; kept Real-ESRGAN result")
        except Exception:
            if progress:
                progress(92, "Face restore skipped; kept Real-ESRGAN result")

    # Final resize to requested target
    w, h = result.size
    if max(w, h) != target:
        scale_to = target / max(w, h)
        result = result.resize((max(1, round(w * scale_to)), max(1, round(h * scale_to))), Image.Resampling.LANCZOS)

    if progress:
        progress(100, "AI enhancement complete")

    meta = {
        "provider": "replicate",
        "upscale_model": REPLICATE_REALESRGAN_MODEL,
        "face_model": REPLICATE_CODEFORMER_MODEL if face_model != "gfpgan" else REPLICATE_GFPGAN_MODEL,
        "face_restore": bool(face_restore),
        "configured": True,
    }
    return result, meta
