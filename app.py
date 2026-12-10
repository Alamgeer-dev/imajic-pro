"""ImageMagic Pro — Flask image editor with server-rendered, indexable pages."""

import base64
import logging
import os
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from io import BytesIO
from xml.sax.saxutils import escape

import numpy as np
from flask import (
    Flask, Response, abort, flash, has_request_context, jsonify, redirect,
    render_template, request, url_for,
)
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    cv2 = None
    CV2_AVAILABLE = False

from analysis import analyze_image, sniff_format
from enhancement import CV2_AVAILABLE as ENHANCEMENT_CV2, PRESETS, enhance_image, get_runtime_model_info
from ai_enhance import enhance_with_ai, provider_status as ai_provider_status
from features_data import (
    ANALYSIS_BY_SLUG, ANALYSIS_FEATURES, ALL_SLUGS, CATEGORIES,
    FEATURE_BY_SLUG, FEATURES,
)
from video_enhance import enhance_video, VIDEO_PRESETS, VIDEO_MODES, CV2_AVAILABLE as VIDEO_CV2_AVAILABLE

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("imajic")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, "templates"),
            static_folder=os.path.join(BASE_DIR, "public", "static"),
            static_url_path="/static")

# Render (and Cloudflare in front of it) terminates TLS and forwards requests
# with X-Forwarded-* headers. Trust one proxy hop so redirects and url_for()
# keep the public https scheme/host.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

# ---------- Configuration (all secrets/limits come from the environment) ----------
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
# Serverless platforms cap request/response bodies at 4.5 MB and may route
# each request to a different instance, so results are embedded in the page
# instead of relying on the in-memory token store.
SERVERLESS = bool(os.environ.get("VERCEL") or os.environ.get("SERVERLESS"))
# Empty means "derive the public URL from the request", which keeps canonical
# links correct on platforms where environment variables are not configured.
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
GOOGLE_VERIFICATION = os.environ.get("GOOGLE_SITE_VERIFICATION", "")
GOOGLE_ANALYTICS_ID = os.environ.get("GOOGLE_ANALYTICS_ID", "")
# Vercel Blob (or any public URL) for browser models.
# Upscale/enhance model (default: model_fp16.onnx)
REAL_ESRGAN_ONNX_URL = os.environ.get("REAL_ESRGAN_ONNX_URL", "").strip()  # legacy
REAL_ESRGAN_ONNX_URLS = [u.strip() for u in os.environ.get("REAL_ESRGAN_ONNX_URLS", "").split(",") if u.strip()]  # legacy
UPSCALE_ONNX_URL = os.environ.get("UPSCALE_ONNX_URL", "").strip() or REAL_ESRGAN_ONNX_URL
UPSCALE_ONNX_URLS = [u.strip() for u in os.environ.get("UPSCALE_ONNX_URLS", "").split(",") if u.strip()] or REAL_ESRGAN_ONNX_URLS
# Face landmarker model for natural skin retouch (MediaPipe .task, not ONNX)
FACE_LANDMARKER_URL = os.environ.get("FACE_LANDMARKER_URL", "").strip()
FACE_LANDMARKER_URLS = [u.strip() for u in os.environ.get("FACE_LANDMARKER_URLS", "").split(",") if u.strip()]
# Legacy LUT retouch model (kept for backward compat; not used by default UI)
RETOUCH_ONNX_URL = os.environ.get("RETOUCH_ONNX_URL", "").strip()
RETOUCH_ONNX_URLS = [u.strip() for u in os.environ.get("RETOUCH_ONNX_URLS", "").split(",") if u.strip()]
MAX_UPLOAD_BYTES = int(os.environ.get(
    "MAX_UPLOAD_BYTES", 4_200_000 if SERVERLESS else 12 * 1024 * 1024
))
MAX_VIDEO_UPLOAD_BYTES = int(os.environ.get(
    "MAX_VIDEO_UPLOAD_BYTES", 4_200_000 if SERVERLESS else 40 * 1024 * 1024
))
MAX_IMAGE_PIXELS = 40_000_000
MAX_OUTPUT_DIM = int(os.environ.get(
    "MAX_OUTPUT_DIM", 2048 if SERVERLESS else 4096
))
PREVIEW_DIM = 900
RESULT_JPEG_QUALITY = int(os.environ.get(
    "RESULT_JPEG_QUALITY", 82 if SERVERLESS else 90
))

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
# Allow the larger of image/video limits at Flask level; endpoints enforce their own caps.
app.config["MAX_CONTENT_LENGTH"] = max(MAX_UPLOAD_BYTES, MAX_VIDEO_UPLOAD_BYTES)
app.config["SITE_URL"] = SITE_URL


def site_url():
    """Public base URL, derived from the request when SITE_URL is unset."""
    if SITE_URL:
        return SITE_URL
    if has_request_context():
        return request.host_url.rstrip("/")
    return "http://localhost:5000"


ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tiff"}
# Analysis reads the file signature itself, so it can also inspect source
# formats that Pillow cannot render pixel-by-pixel.
ANALYSIS_EXTENSIONS = ALLOWED_EXTENSIONS | {
    "psd", "svg", "xcf", "kra", "ai", "eps", "pdf", "ico",
}

# In-memory store for generated results. On a multi-instance host, replace this
# with object storage (S3/GCS) so download tokens work on every instance.
RESULT_STORE = {}
STORE_LOCK = threading.Lock()
STORE_TTL = 30 * 60
STORE_MAX = 60


@app.context_processor
def inject_site_context():
    return {
        "site_url": site_url(),
        "google_verification": GOOGLE_VERIFICATION,
        "google_analytics_id": GOOGLE_ANALYTICS_ID,
        "all_features": FEATURES,
        "analysis_features": ANALYSIS_FEATURES,
        "categories": CATEGORIES,
        "current_year": datetime.now(timezone.utc).year,
    }


def allowed_file(filename, for_analysis=False):
    if "." not in filename:
        return False
    extension = filename.rsplit(".", 1)[1].lower()
    return extension in (ANALYSIS_EXTENSIONS if for_analysis else ALLOWED_EXTENSIONS)


def open_upload(raw):
    """Decode an upload, or return None when the container is not raster."""
    try:
        img = Image.open(BytesIO(raw))
        img.load()
        return img
    except Exception:
        return None


def clamp(value, low, high):
    return max(low, min(high, value))


def number(form, key, default, low, high, cast=float):
    try:
        return clamp(cast(form.get(key, default)), low, high)
    except (TypeError, ValueError):
        return default


def to_rgb(img):
    """Flatten transparency onto white so every filter receives an RGB image."""
    if img.mode in ("RGBA", "LA", "P") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def pil_to_base64(img, max_dim=PREVIEW_DIM, quality=82):
    """Small JPEG data URI for fast, index-friendly previews."""
    preview = to_rgb(img)
    if max(preview.size) > max_dim:
        preview.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
    buffered = BytesIO()
    preview.save(buffered, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buffered.getvalue()).decode()


def prune_store():
    now = time.time()
    with STORE_LOCK:
        for token in [t for t, item in RESULT_STORE.items()
                      if now - item["ts"] > STORE_TTL]:
            RESULT_STORE.pop(token, None)
        while len(RESULT_STORE) > STORE_MAX:
            RESULT_STORE.pop(next(iter(RESULT_STORE)), None)


def encode_result(img):
    """Return (jpeg_bytes, (width, height)) for a finished result."""
    result = to_rgb(img)
    if max(result.size) > MAX_OUTPUT_DIM:
        result.thumbnail((MAX_OUTPUT_DIM, MAX_OUTPUT_DIM), Image.Resampling.LANCZOS)
    buffered = BytesIO()
    result.save(buffered, format="JPEG", quality=RESULT_JPEG_QUALITY, optimize=True)
    return buffered.getvalue(), result.size


def store_result(img):
    """Keep a result in memory and return (token, dimensions, jpeg_bytes)."""
    data, size = encode_result(img)
    token = uuid.uuid4().hex
    with STORE_LOCK:
        RESULT_STORE[token] = {
            "data": data,
            "mime": "image/jpeg",
            "ts": time.time(),
            "dimensions": size,
        }
    prune_store()
    return token, size, data


# ==================== Enhancement and effect functions ====================

def enhance_to_2k(img):
    """Auto clear, auto adjust and retouch while upscaling to 2K."""
    return enhance_image(img, {"mode": "2k", "preset": "auto", "auto": True})


def enhance_to_4k(img):
    """Auto clear, auto adjust and retouch while upscaling to 4K."""
    return enhance_image(img, {"mode": "4k", "preset": "auto", "auto": True})


def apply_cinematic_dark(img, strength=1.0):
    img = to_rgb(img)
    width, height = img.size
    lab = img.convert("LAB")

    # int16 prevents uint8 wrap-around when shadows are pushed towards teal.
    l_np = np.array(lab.getchannel("L"), dtype=np.int16)
    a_np = np.array(lab.getchannel("A"), dtype=np.int16)
    b_np = np.array(lab.getchannel("B"), dtype=np.int16)

    shadow = l_np < 90
    a_np[shadow] -= 25
    b_np[shadow] += 30

    skin = (l_np > 100) & (a_np > 125) & (a_np < 140) & (b_np > 120)
    a_np[skin] += 25
    b_np[skin] -= 15

    graded = np.stack([
        np.clip(l_np, 0, 255).astype(np.uint8),
        np.clip(a_np, 0, 255).astype(np.uint8),
        np.clip(b_np, 0, 255).astype(np.uint8),
    ], axis=2)
    img = Image.fromarray(graded, "LAB").convert("RGB")

    img = ImageEnhance.Contrast(img).enhance(clamp(1.6 * strength, 0.1, 3.0))
    img = ImageEnhance.Brightness(img).enhance(clamp(0.85 * strength, 0.1, 2.0))

    array = np.array(img, dtype=np.int16)
    noise = np.random.normal(0, 12 * strength, array.shape)
    img = Image.fromarray(np.clip(array + noise, 0, 255).astype(np.uint8))

    yy = np.linspace(-1, 1, height, dtype=np.float32)[:, None]
    xx = np.linspace(-1, 1, width, dtype=np.float32)[None, :]
    distance = np.sqrt(xx * xx + yy * yy) / np.sqrt(2)
    vignette = np.clip(1.0 - 0.55 * np.clip((distance - 0.25) / 0.75, 0, 1), 0.45, 1.0)
    array = np.array(img, dtype=np.float32)
    return Image.fromarray((array * vignette[:, :, None]).astype(np.uint8))


def apply_4k_pro(img, strength=1.0):
    img = to_rgb(img)
    img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=150, threshold=3))
    img = ImageEnhance.Contrast(img).enhance(clamp(1.3 * strength, 0.1, 3.0))
    img = ImageEnhance.Color(img).enhance(clamp(1.35 * strength, 0.0, 3.0))

    r, g, b = img.split()
    r = r.point(lambda i: min(255, int(i * 1.05)))
    g = g.point(lambda i: min(255, int(i * 0.98)))
    return Image.merge("RGB", (r, g, b)).filter(ImageFilter.SHARPEN)


def apply_portrait_mode(img_path, blur_strength=15, edge_smoothness=7):
    try:
        if CV2_AVAILABLE:
            image = cv2.imread(img_path)
            if image is None:
                raise RuntimeError("OpenCV could not load the image")
            try:
                import mediapipe as mp

                rgb_image = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
                with mp.solutions.selfie_segmentation.SelfieSegmentation(
                    model_selection=1
                ) as segmenter:
                    mask = segmenter.process(rgb_image).segmentation_mask
                mask = (mask > 0.6).astype(np.uint8) * 255
                kernel = max(3, int(edge_smoothness) * 2 + 1)
                mask = cv2.GaussianBlur(mask, (kernel, kernel), 0)
                bg_kernel = max(3, int(blur_strength) * 2 + 1)
                blurred_bg = cv2.GaussianBlur(image, (bg_kernel, bg_kernel), 0)
                alpha = (mask.astype(np.float32) / 255.0)[:, :, None]
                result = image * alpha + blurred_bg * (1 - alpha)
                return Image.fromarray(cv2.cvtColor(result.astype(np.uint8), cv2.COLOR_BGR2RGB))
            except ImportError:
                logger.info("MediaPipe not installed — using oval portrait mask")
    except Exception as exc:
        logger.warning("Portrait segmentation failed: %s", exc)

    img = to_rgb(Image.open(img_path))
    width, height = img.size
    mask = Image.new("L", img.size, 0)
    draw = ImageDraw.Draw(mask)
    pad_x, pad_y = width * 0.15, height * 0.15
    draw.ellipse((pad_x, pad_y, width - pad_x, height - pad_y), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(max(1, edge_smoothness)))
    return Image.composite(img, img.filter(ImageFilter.GaussianBlur(blur_strength)), mask)


def apply_sepia(img):
    gray = np.asarray(ImageOps.grayscale(to_rgb(img)), dtype=np.float32)
    channels = [
        np.clip(gray * 1.2, 0, 255).astype(np.uint8),
        np.clip(gray * 1.0, 0, 255).astype(np.uint8),
        np.clip(gray * 0.8, 0, 255).astype(np.uint8),
    ]
    return Image.fromarray(np.stack(channels, axis=2), "RGB")


def process_image(img, feature, form):
    try:
        if feature == "real_time_enhance":
            # Real-time browser Enhance Studio handles this feature (ONNX + face retouch).
            return None
        if feature == "grayscale":
            return ImageOps.grayscale(to_rgb(img))
        if feature == "cinematic_dark":
            return apply_cinematic_dark(img, number(form, "effect_strength", 100, 50, 150, int) / 100)
        if feature == "4k_pro":
            return apply_4k_pro(img, number(form, "effect_strength", 100, 50, 150, int) / 100)
        if feature == "resize":
            width = number(form, "width", 800, 1, 4096, int)
            height = number(form, "height", 600, 1, 4096, int)
            return to_rgb(img).resize((int(width), int(height)), Image.Resampling.LANCZOS)
        if feature == "brightness":
            factor = 1 + number(form, "brightness_value", 0, -100, 100, int) / 100
            return ImageEnhance.Brightness(to_rgb(img)).enhance(factor)
        if feature == "contrast":
            return ImageEnhance.Contrast(to_rgb(img)).enhance(number(form, "contrast_value", 1.0, 0.5, 3.0))
        if feature == "rotate":
            angle = number(form, "angle", 90, -360, 360, int)
            return to_rgb(img).rotate(-angle, expand=True, resample=Image.Resampling.BICUBIC)
        if feature == "edge":
            return ImageOps.grayscale(to_rgb(img)).filter(ImageFilter.FIND_EDGES).convert("RGB")
        if feature == "blur":
            return to_rgb(img).filter(ImageFilter.GaussianBlur(number(form, "blur_radius", 3, 0, 20, int)))
        if feature == "sharpen":
            return to_rgb(img).filter(ImageFilter.SHARPEN)
        if feature == "filter":
            kind = form.get("filter_type", "sepia")
            if kind == "sepia":
                return apply_sepia(img)
            if kind == "warm":
                return ImageEnhance.Brightness(
                    ImageEnhance.Color(to_rgb(img)).enhance(1.5)).enhance(1.1)
            if kind == "cool":
                return ImageEnhance.Brightness(
                    ImageEnhance.Color(to_rgb(img)).enhance(0.7)).enhance(0.95)
            if kind == "vintage":
                return ImageEnhance.Contrast(
                    ImageOps.grayscale(to_rgb(img)).convert("RGB")).enhance(1.8)
        if feature == "portrait":
            blur = number(form, "portrait_blur", 15, 1, 30, int)
            smooth = number(form, "portrait_smooth", 7, 1, 10, int)
            handle, temp_path = tempfile.mkstemp(prefix="imajic_", suffix=".jpg")
            os.close(handle)
            try:
                to_rgb(img).save(temp_path, "JPEG", quality=95)
                return apply_portrait_mode(temp_path, blur, smooth)
            finally:
                if os.path.isfile(temp_path):
                    os.remove(temp_path)
        return to_rgb(img)
    except Exception as exc:
        logger.exception("Processing failed for '%s': %s", feature, exc)
        return None


# ==================== Routes ====================

@app.route("/", methods=["GET", "POST"])
def index():
    selected = request.form.get("feature", "") if request.method == "POST" else request.args.get("feature", "")
    context = {
        "original_image": None,
        "processed_image": None,
        "result_url": None,
        "download_url": None,
        "result_data_uri": None,
        "download_name": None,
        "analysis_result": None,
        "analysis_feature": None,
        "selected_feature": selected,
        "result_dimensions": None,
    }

    if request.method == "POST":
        if "image" not in request.files or not request.files["image"].filename:
            flash("Please choose an image first.")
            return redirect(url_for("index", feature=selected))

        file = request.files["image"]
        is_analysis = selected in ANALYSIS_BY_SLUG
        if not allowed_file(file.filename, for_analysis=is_analysis):
            flash("That file type is not supported. Use PNG, JPG, GIF, BMP, WebP or TIFF.")
            return redirect(url_for("index", feature=selected))

        if selected not in ALL_SLUGS:
            flash("Please select a valid feature.")
            return redirect(url_for("index"))

        file_data = file.read()
        if not file_data:
            flash("That file is empty. Please choose another image.")
            return redirect(url_for("index", feature=selected))

        img = open_upload(file_data)
        if img is None and (not is_analysis or not sniff_format(file_data)):
            logger.warning("Could not open upload: %s", file.filename)
            flash("That file could not be read as an image.")
            return redirect(url_for("index", feature=selected))

        if img is not None:
            context["original_image"] = pil_to_base64(img)

        if is_analysis:
            context["analysis_feature"] = ANALYSIS_BY_SLUG[selected]
            try:
                context["analysis_result"] = analyze_image(
                    selected, img, file.filename, file_data
                )
            except Exception:
                logger.exception("Analysis failed for '%s'", selected)
                flash("Analysis failed. Please try another image.")
                return redirect(url_for("index", feature=selected))
            flash("Analysis complete.")
        else:
            result = process_image(img, selected, request.form)
            if result is None:
                flash("Processing failed. Please try a smaller image or another feature.")
            else:
                token, dimensions, result_bytes = store_result(result)
                context["processed_image"] = pil_to_base64(result)
                context["result_url"] = url_for("result_image", token=token)
                context["download_url"] = url_for("download_image", token=token)
                context["result_dimensions"] = dimensions
                if SERVERLESS:
                    # Another function instance may serve the download request,
                    # so carry the finished JPEG with the page itself.
                    context["result_data_uri"] = (
                        "data:image/jpeg;base64,"
                        + base64.b64encode(result_bytes).decode()
                    )
                    context["download_name"] = "imajic-result.jpg"
                flash("Image processed successfully!")

        return render_template("index.html", **context)

    return render_template("index.html", **context)


def upscale_model_urls():
    """Preferred browser upscale ONNX model URLs (Vercel Blob/public URL first)."""
    urls = []
    for u in [UPSCALE_ONNX_URL, *UPSCALE_ONNX_URLS]:
        if u and u not in urls:
            urls.append(u)
    return urls


def face_landmarker_model_urls():
    """Preferred browser face-landmarker model URLs (Vercel Blob/public URL first)."""
    urls = []
    for u in [FACE_LANDMARKER_URL, *FACE_LANDMARKER_URLS]:
        if u and u not in urls:
            urls.append(u)
    return urls


def retouch_model_urls():
    """Legacy LUT retouch ONNX URLs (kept for backward compat)."""
    urls = []
    for u in [RETOUCH_ONNX_URL, *RETOUCH_ONNX_URLS]:
        if u and u not in urls:
            urls.append(u)
    return urls


# Backward-compat name used by older code paths.
def onnx_model_urls():
    return upscale_model_urls()


@app.route("/video-enhance")
def video_enhance_page():
    return render_template("video_enhance.html", video_presets=VIDEO_PRESETS, video_modes=VIDEO_MODES, cv2_available=VIDEO_CV2_AVAILABLE)


@app.route("/api/video-enhance", methods=["POST"])
def api_video_enhance():
    if not VIDEO_CV2_AVAILABLE:
        return jsonify(ok=False, error="Video enhancement requires OpenCV (opencv-python-headless) installed on server."), 500
    if "video" not in request.files or not request.files["video"].filename:
        return jsonify(ok=False, error="Please choose a video file."), 400

    file = request.files["video"]
    filename = file.filename or "video.mp4"
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ".mp4"
    if ext not in {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}:
        return jsonify(ok=False, error="Unsupported video format. Use MP4, MOV, WEBM, MKV."), 400

    # One-click auto mode (like image enhance). Ignore manual tuning from client.
    preset = "auto_retouch"
    mode = "fullhd"
    strength = 100
    try:
        max_seconds = float(os.environ.get("VIDEO_MAX_SECONDS_DEFAULT", "15"))
    except (TypeError, ValueError):
        max_seconds = 15.0
    max_seconds = max(2.0, min(60.0, max_seconds))

    in_fd, in_path = tempfile.mkstemp(prefix="imajic_vid_in_", suffix=ext)
    os.close(in_fd)
    out_fd, out_path = tempfile.mkstemp(prefix="imajic_vid_out_", suffix=".mp4")
    os.close(out_fd)
    try:
        file.save(in_path)
        size = os.path.getsize(in_path)
        max_video_bytes = int(os.environ.get("MAX_VIDEO_UPLOAD_BYTES", str(40 * 1024 * 1024)))
        if size <= 0:
            return jsonify(ok=False, error="Uploaded video is empty."), 400
        if size > max_video_bytes:
            return jsonify(ok=False, error=f"Video too large (max {max_video_bytes // (1024*1024)} MB for this server)."), 413

        meta = enhance_video(
            in_path,
            out_path,
            preset=preset,
            mode=mode,
            strength=strength,
            max_seconds=max_seconds,
            max_frames=int(os.environ.get("MAX_VIDEO_FRAMES", "450")),
        )

        with open(out_path, "rb") as f:
            data = f.read()
        token = uuid.uuid4().hex
        with STORE_LOCK:
            RESULT_STORE[token] = {
                "data": data,
                "mime": "video/mp4",
                "ts": time.time(),
                "dimensions": (meta.get("output_width", 0), meta.get("output_height", 0)),
                "kind": "video",
                "name": "imajic-video-enhanced.mp4",
            }
        prune_store()
        payload = dict(
            ok=True,
            result_url=url_for("result_image", token=token),
            download_url=url_for("download_image", token=token),
            meta=meta,
        )
        if SERVERLESS:
            payload["download_data"] = "data:video/mp4;base64," + base64.b64encode(data).decode()
            payload["download_name"] = "imajic-video-enhanced.mp4"
        return jsonify(payload)
    except RuntimeError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        logger.exception("Video enhancement failed")
        return jsonify(ok=False, error="Video enhancement failed. Try a shorter/smaller clip."), 500
    finally:
        for p in (in_path, out_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


@app.route("/enhance")
def enhance_studio():
    return render_template(
        "enhance.html",
        upscale_model_urls=upscale_model_urls(),
        face_landmarker_model_urls=face_landmarker_model_urls(),
        retouch_model_urls=retouch_model_urls(),
    )


@app.route("/api/models")
def api_models():
    info = get_runtime_model_info(request.args.get("model"))
    info["ai"] = ai_provider_status()
    return jsonify(ok=True, **info)


@app.route("/api/enhance", methods=["POST"])
def api_enhance():
    """One-click Real-ESRGAN enhancement (backend)."""
    if "image" not in request.files or not request.files["image"].filename:
        return jsonify(ok=False, error="Please choose an image."), 400

    file = request.files["image"]
    if not allowed_file(file.filename):
        return jsonify(ok=False, error="Unsupported image type."), 400

    preset = "auto_retouch"
    settings = dict(PRESETS[preset]["settings"])
    # Frontend uses Real-ESRGAN ONNX from Vercel Blob (no API token). This API is fallback only.
    settings["preset"] = preset
    settings["mode"] = "2k"
    settings["quality_mode"] = "fast"
    settings["model"] = request.form.get("model") or None
    settings["face_restore"] = False
    settings["face_model"] = "none"
    settings["auto"] = True
    settings["_explicit"] = []

    stages = []

    def progress(percent, message):
        stages.append({"percent": percent, "message": message})
        logger.info("Enhance %s%%: %s", percent, message)

    started = time.time()
    try:
        img = Image.open(BytesIO(file.read()))
        img.load()
    except Exception:
        return jsonify(ok=False, error="That file could not be read as an image."), 400

    ai_meta = None
    try:
        if settings["quality_mode"] == "ai":
            result, ai_meta = enhance_with_ai(img, settings, progress=progress)
        else:
            result = enhance_image(img, settings, progress=progress)
    except Exception as exc:
        logger.exception("Enhance Studio processing failed")
        msg = str(exc)
        if settings["quality_mode"] == "ai":
            return jsonify(ok=False, error=msg, ai_required=True), 500
        return jsonify(ok=False, error="Enhancement failed. Try a smaller image."), 500

    token, dimensions, result_bytes = store_result(result)
    model_info = get_runtime_model_info(settings.get("model"))
    if ai_meta:
        model_info = {
            **model_info,
            "selected_name": f"Real-ESRGAN + {ai_meta.get('face_model','Face Restore').split('/')[-1]} (AI)",
            "backend": "external-ai-api",
            "ai": {**ai_provider_status(), **ai_meta},
        }
    else:
        model_info["ai"] = ai_provider_status()
    payload = dict(
        ok=True,
        preview=pil_to_base64(result, max_dim=900, quality=82),
        result_url=url_for("result_image", token=token),
        download_url=url_for("download_image", token=token),
        width=dimensions[0],
        height=dimensions[1],
        elapsed_ms=int((time.time() - started) * 1000),
        preset=preset,
        preset_label=PRESETS[preset]["label"],
        mode=settings["mode"],
        auto=bool(settings["auto"]),
        quality_mode=settings["quality_mode"],
        model=model_info,
        ai_used=bool(ai_meta),
        face_retouch=(
            preset in ("portrait", "face_beauty") or
            any("face(s)" in s["message"] and not s["message"].startswith("Detected 0")
                for s in stages)
        ),
        stages=stages,
    )
    if SERVERLESS:
        payload["download_data"] = (
            "data:image/jpeg;base64," + base64.b64encode(result_bytes).decode()
        )
        payload["download_name"] = "imajic-result.jpg"
    return jsonify(payload)


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    """Fast JSON endpoint used by the real-time analysis panel."""
    if "image" not in request.files or not request.files["image"].filename:
        return jsonify(ok=False, error="Please choose an image first."), 400

    file = request.files["image"]
    feature = request.form.get("feature", "")
    if feature not in ANALYSIS_BY_SLUG:
        return jsonify(ok=False, error="Choose a valid analysis check."), 400
    if not allowed_file(file.filename, for_analysis=True):
        return jsonify(ok=False, error="Unsupported file type."), 400

    raw = file.read()
    if not raw:
        return jsonify(ok=False, error="That file is empty."), 400

    img = open_upload(raw)
    if img is None and not sniff_format(raw):
        return jsonify(ok=False, error="That file could not be read as an image."), 400

    started = time.time()
    try:
        result = analyze_image(feature, img, file.filename, raw)
    except Exception:
        logger.exception("API analysis failed for '%s'", feature)
        return jsonify(ok=False, error="Analysis failed. Please try another image."), 500

    return jsonify(
        ok=True,
        feature=feature,
        feature_name=ANALYSIS_BY_SLUG[feature]["name"],
        elapsed_ms=int((time.time() - started) * 1000),
        result=result,
    )


@app.route("/features")
def features():
    return render_template("features.html",
                           features=FEATURES,
                           analysis_features=ANALYSIS_FEATURES,
                           categories=CATEGORIES)


@app.route("/features/<slug>")
def feature_detail(slug):
    feature = FEATURE_BY_SLUG.get(slug) or ANALYSIS_BY_SLUG.get(slug)
    if feature is None:
        abort(404)
    related = [item for item in FEATURES
               if item["category"] == feature["category"] and item["slug"] != slug][:3]
    enhance_preset = {"retouch": "portrait", "restore": "restore"}.get(slug)
    return render_template("feature.html", feature=feature, related=related,
                           enhance_preset=enhance_preset)


def _store_item_or_404(token):
    item = RESULT_STORE.get(token)
    if not item:
        abort(404)
    return item


@app.route("/result/<token>")
def result_image(token):
    """Serve a processed image/video result (keeps original endpoint name for url_for)."""
    item = _store_item_or_404(token)
    response = Response(item["data"], mimetype=item.get("mime", "application/octet-stream"))
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


# Alias name used by newer code
result_file = result_image


@app.route("/download/<token>")
def download_image(token):
    """Download a processed result (keeps original endpoint name for url_for)."""
    item = _store_item_or_404(token)
    mime = item.get("mime", "application/octet-stream")
    name = item.get("name")
    if not name:
        ext = "mp4" if mime == "video/mp4" else "jpg"
        name = f"processed-{token[:8]}.{ext}"
    response = Response(item["data"], mimetype=mime)
    response.headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


# Alias name used by newer code
download_file = download_image


@app.route("/robots.txt")
def robots():
    body = f"User-agent: *\nAllow: /\n\nSitemap: {site_url()}/sitemap.xml\n"
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    today = datetime.now(timezone.utc).date().isoformat()
    paths = ["/", "/enhance", "/video-enhance", "/features"] + [
        f"/features/{slug}" for slug in list(FEATURE_BY_SLUG) + list(ANALYSIS_BY_SLUG)
    ]
    urls = "".join(
        f"<url><loc>{escape(site_url() + path)}</loc>"
        f"<lastmod>{today}</lastmod><changefreq>weekly</changefreq>"
        f"<priority>{'1.0' if path == '/' else '0.7'}</priority></url>"
        for path in paths
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return Response(xml, mimetype="application/xml")


@app.route("/healthz")
def healthz():
    return jsonify(status="ok", cv2=CV2_AVAILABLE)


@app.errorhandler(404)
def not_found(_error):
    return render_template("error.html", code=404,
                           title="Page not found",
                           message="The page you were looking for does not exist."), 404


@app.errorhandler(413)
def too_large(_error):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, error="That image is too large. Please use a smaller file."), 413
    flash("That image is too large. Please upload a file under the size limit.")
    return redirect(url_for("index"))


@app.errorhandler(500)
def server_error(error):
    logger.exception("Server error: %s", error)
    return render_template("error.html", code=500,
                           title="Something went wrong",
                           message="Please try again with a smaller image."), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", host="0.0.0.0", port=port)
