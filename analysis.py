"""Explainable, offline image forensics for the two analysis tools.

Design rules
------------
* Metadata that names a generative tool is strong evidence and is reported as
  such. Everything else is treated as a *signal*, never as proof.
* When the evidence is weak the analyzer answers "Inconclusive" instead of
  guessing. This is what keeps the check from accusing ordinary photos.
* All work is local, deterministic and fast enough to run on file select
  (no network calls, no model download).
"""

import re
import struct
import zlib

import numpy as np
from PIL import Image, ExifTags

# ---------------------------------------------------------------------------
# Format detection
# ---------------------------------------------------------------------------

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

FORMAT_LABELS = {
    "JPEG": "JPEG",
    "PNG": "PNG",
    "GIF": "GIF",
    "WEBP": "WebP",
    "BMP": "BMP",
    "TIFF": "TIFF",
    "PSD": "Photoshop (PSD)",
    "XCF": "GIMP (XCF)",
    "KRA": "Krita (KRA)",
    "SVG": "SVG",
    "PDF": "PDF",
    "AI": "Adobe Illustrator (AI)",
    "EPS": "EPS",
    "ICO": "ICO",
    "ZIP": "ZIP archive",
    "UNKNOWN": "unknown",
}

LAYERED_FORMATS = {"PSD", "XCF", "KRA"}
VECTOR_FORMATS = {"SVG", "PDF", "AI", "EPS"}
RASTER_FORMATS = {"JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF", "ICO"}


def sniff_format(raw_bytes):
    """Identify a file from its signature, independent of the extension."""
    if not raw_bytes:
        return None
    head = raw_bytes[:4096]
    if head.startswith(PNG_SIGNATURE):
        return "PNG"
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WEBP"
    if head[:2] == b"BM":
        return "BMP"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "TIFF"
    if head[:4] == b"8BPS":
        return "PSD"
    if head[:5] == b"%PDF-":
        return "PDF"
    if head[:4] == b"\x00\x00\x01\x00":
        return "ICO"
    if head[:8].lower() == b"gimp xcf":
        return "XCF"
    if head[:4] == b"PK\x03\x04":
        window = raw_bytes[:8192].lower()
        if b"application/x-krita" in window or b"krita" in window:
            return "KRA"
        return "ZIP"
    text = head[:2048].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if text.startswith(b"<?xml") or text.startswith(b"<svg"):
        return "SVG"
    if text.startswith(b"%!ps-adobe") or text.startswith(b"%!ps"):
        if b"adobe illustrator" in raw_bytes[:65536].lower():
            return "AI"
        return "EPS"
    return None


def _format_name(fmt):
    return FORMAT_LABELS.get(fmt, (fmt or "unknown").lower())


def _has_apng(raw_bytes):
    """Walk PNG chunks up to the first IDAT and look for acTL."""
    if not raw_bytes or raw_bytes[:8] != PNG_SIGNATURE:
        return False
    pos = 8
    total = len(raw_bytes)
    while pos + 8 <= total:
        try:
            length = struct.unpack(">I", raw_bytes[pos:pos + 4])[0]
        except struct.error:
            return False
        chunk_type = raw_bytes[pos + 4:pos + 8]
        if chunk_type == b"acTL":
            return True
        if chunk_type == b"IDAT" or length > 20_000_000:
            return False
        pos += 12 + length
    return False


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _to_rgb(img):
    """Flatten transparency onto white so every downstream filter gets RGB."""
    if img.mode in ("RGBA", "LA", "P") or "transparency" in img.info:
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return img.convert("RGB")


def has_icc(img):
    return bool(img is not None and img.info.get("icc_profile"))


def _scalar_text(value, limit=600):
    """Return a short printable form for an EXIF/info value, or ''."""
    if value is None or isinstance(value, (bytes, bytearray, dict, list, tuple)):
        return ""
    if isinstance(value, bool):
        return ""
    try:
        text = str(value)
    except Exception:
        return ""
    text = text.strip()
    return text[:limit]


def _decode_bytes(value, limit=2_000_000):
    if isinstance(value, (bytes, bytearray)):
        return bytes(value[:limit]).decode("utf-8", errors="ignore")
    return str(value)


def _png_text_chunks(raw_bytes):
    """Read tEXt/zTXt/iTXt chunks; many generators store their prompt here."""
    if not raw_bytes or raw_bytes[:8] != PNG_SIGNATURE:
        return {}
    out = {}
    pos = 8
    total = len(raw_bytes)
    while pos + 8 <= total:
        try:
            length = struct.unpack(">I", raw_bytes[pos:pos + 4])[0]
        except struct.error:
            break
        if length > 20_000_000 or pos + 12 + length > total:
            break
        chunk_type = raw_bytes[pos + 4:pos + 8]
        if chunk_type in (b"tEXt", b"zTXt", b"iTXt"):
            data = raw_bytes[pos + 8:pos + 8 + length]
            try:
                if chunk_type == b"tEXt":
                    key, _, val = data.partition(b"\x00")
                elif chunk_type == b"zTXt":
                    key, _, rest = data.partition(b"\x00")
                    val = zlib.decompress(rest[1:]) if len(rest) > 1 else b""
                else:
                    key, _, rest = data.partition(b"\x00")
                    if len(rest) > 3:
                        compressed = rest[0] == 1
                        _, _, rest = rest.partition(b"\x00")  # language tag
                        _, _, text = rest.partition(b"\x00")  # translated keyword
                        val = zlib.decompress(text) if compressed else text
                    else:
                        val = b""
                out[key.decode("latin-1", errors="ignore")] = val.decode(
                    "utf-8", errors="ignore"
                )
            except (zlib.error, ValueError, IndexError):
                pass
        pos += 12 + length
    return out


# ---------------------------------------------------------------------------
# AI-detection vocabulary
# ---------------------------------------------------------------------------

# Markers specific enough to be trusted anywhere in the metadata.
AI_MARKERS_SPECIFIC = (
    ("midjourney", "Midjourney"),
    ("stable diffusion", "Stable Diffusion"),
    ("stablediffusion", "Stable Diffusion"),
    ("stable-diffusion", "Stable Diffusion"),
    ("automatic1111", "AUTOMATIC1111"),
    ("a1111", "AUTOMATIC1111"),
    ("comfyui", "ComfyUI"),
    ("invokeai", "InvokeAI"),
    ("fooocus", "Fooocus"),
    ("dreamstudio", "DreamStudio"),
    ("novelai", "NovelAI"),
    ("pixai", "PixAI"),
    ("leonardo.ai", "Leonardo AI"),
    ("leonardo ai", "Leonardo AI"),
    ("dall-e", "DALL·E"),
    ("dall·e", "DALL·E"),
    ("dalle", "DALL·E"),
    ("gpt-image", "GPT Image"),
    ("gpt image", "GPT Image"),
    ("chatgpt", "ChatGPT"),
    ("sdxl", "SDXL"),
    ("flux.1", "FLUX.1"),
    ("black forest labs", "FLUX (Black Forest Labs)"),
    ("ideogram", "Ideogram"),
    ("nightcafe", "NightCafe"),
    ("artbreeder", "Artbreeder"),
    ("craiyon", "Craiyon"),
    ("negative prompt", "generation parameters"),
    ("cfg scale", "generation parameters"),
    ("generative fill", "Adobe Generative Fill"),
)

# Short or common words only trusted inside a software/creator field.
AI_MARKERS_AMBIGUOUS = (
    ("openai", "OpenAI"),
    ("sora", "Sora"),
    ("runway", "Runway"),
    ("firefly", "Adobe Firefly"),
    ("krea", "Krea"),
    ("recraft", "Recraft"),
    ("deepai", "DeepAI"),
)

GENERATION_PARAM_RE = re.compile(
    r"(?:\bsteps\s*:\s*\d+|\bsampler\s*:\s*[a-z0-9_ ]+|\bcfg\s*scale\s*:\s*[\d.]+"
    r"|\bseed\s*:\s*\d+|\bnegative prompt\s*:)",
    re.IGNORECASE,
)

SOFTWARE_KEYS = {
    "software", "creator", "creatortool", "creatortoolname", "artist",
    "imagecreator", "history", "parameters", "prompt", "workflow",
    "negative_prompt", "xmp", "xml:com.adobe.xmp", "comment", "description",
    "imagedescription", "usercomment",
}

GENERATOR_FILENAME_RE = re.compile(
    r"(midjourney|stable[\s_-]?diffusion|sdxl|dall[\s_-]?e|chatgpt|gpt[\s_-]?image"
    r"|gemini[\s_-]?(generated|image)|comfyui|flux[\s_-]?1|ideogram|leonardo)",
    re.IGNORECASE,
)

# Exact output sizes used by popular generators (both orientations).
GENERATOR_SIZES = {
    (512, 512), (768, 768), (1024, 1024), (1328, 1328), (2048, 2048),
    (896, 1152), (1152, 896), (832, 1216), (1216, 832),
    (768, 1344), (1344, 768), (640, 1536), (1536, 640),
    (1024, 1792), (1792, 1024), (1024, 1536), (1536, 1024),
    (1456, 816), (816, 1456), (1232, 928), (928, 1232),
}

NON_CAMERA_MAKES = {
    "adobe", "canva", "microsoft", "google", "figma", "sketch", "affinity",
    "gimp", "krita", "corel", "paint.net", "pixlr", "photopea", "openai",
}

EDITOR_MARKERS = (
    ("adobe photoshop", "Adobe Photoshop"),
    ("photoshop", "Adobe Photoshop"),
    ("adobe lightroom", "Adobe Lightroom"),
    ("lightroom", "Adobe Lightroom"),
    ("gimp", "GIMP"),
    ("canva", "Canva"),
    ("snapseed", "Snapseed"),
    ("picsart", "PicsArt"),
    ("vsco", "VSCO"),
    ("pixlr", "Pixlr"),
    ("photopea", "Photopea"),
    ("paint.net", "Paint.NET"),
    ("affinity photo", "Affinity Photo"),
    ("capture one", "Capture One"),
    ("darktable", "darktable"),
    ("rawtherapee", "RawTherapee"),
    ("android gallery", "Android Gallery"),
    ("samsung gallery", "Samsung Gallery"),
    ("google photos", "Google Photos"),
    ("microsoft paint", "Microsoft Paint"),
    ("instagram", "Instagram"),
)

CAMERA_TAGS = (
    "Make", "Model", "LensModel", "LensMake", "FNumber", "ExposureTime",
    "ISOSpeedRatings", "PhotographicSensitivity", "FocalLength",
    "FocalLengthIn35mmFilm", "DateTimeOriginal", "CreateDate", "MeteringMode",
    "ExposureProgram", "Flash", "WhiteBalance", "GPSLatitude", "GPSLongitude",
)


def _marker_pattern(marker):
    return re.compile(
        r"(?<![a-z0-9])" + re.escape(marker) + r"(?![a-z0-9])", re.IGNORECASE
    )


def _find_specific_markers(text):
    found = {}
    lowered = text.lower()
    for marker, label in AI_MARKERS_SPECIFIC:
        if marker in lowered and label not in found.values():
            # Exact substring is fine for multi-word/long markers; short ones
            # get a word-boundary check to avoid "a1111" inside a hash.
            if len(marker) <= 6 and marker not in ("sdxl", "dalle", "sora"):
                if not _marker_pattern(marker).search(text):
                    continue
            found[marker] = label
    return found


def _find_ambiguous_markers(software_text):
    found = {}
    for marker, label in AI_MARKERS_AMBIGUOUS:
        if _marker_pattern(marker).search(software_text):
            found[marker] = label
    return found


# ---------------------------------------------------------------------------
# Metadata collection
# ---------------------------------------------------------------------------

def _collect_metadata(img, raw_bytes, filename):
    """Return (metadata_text, raw_text, software_text, exif_fields, png_text).

    ``metadata_text`` deliberately excludes decoded pixel bytes and the
    filename: pixel bytes can contain random ASCII, and a filename is a hint,
    not file metadata.
    """
    metadata = []
    software = []
    exif_fields = {}
    png_text = {}

    if img is not None:
        try:
            exif = img.getexif()
        except Exception:
            exif = None
        if exif is not None:
            for tag_id, value in exif.items():
                name = ExifTags.TAGS.get(tag_id, str(tag_id))
                text = _scalar_text(value)
                if text:
                    exif_fields.setdefault(name, text)
                    metadata.append(f"{name}: {text}")
            # Exif and GPS are sub-IFDs on modern files.
            for ifd_id in (0x8769, 0x8825):
                try:
                    sub = exif.get_ifd(ifd_id)
                except Exception:
                    continue
                for tag_id, value in sub.items():
                    name = ExifTags.TAGS.get(tag_id, str(tag_id))
                    text = _scalar_text(value)
                    if text:
                        exif_fields.setdefault(name, text)
                        metadata.append(f"{name}: {text}")

        for key, value in img.info.items():
            key_l = str(key).lower()
            if key_l in ("exif", "icc_profile"):
                continue
            text = _decode_bytes(value)
            if not text:
                continue
            metadata.append(f"{key}: {text}")
            if key_l in SOFTWARE_KEYS:
                software.append(text)

    png_text = _png_text_chunks(raw_bytes)
    for key, value in png_text.items():
        metadata.append(f"{key}: {value}")
        if str(key).lower() in SOFTWARE_KEYS:
            software.append(value)

    # XMP and C2PA live in raw metadata segments. Only the head/tail are
    # decoded so a 12 MB photo stays fast. This text is used for C2PA only.
    raw_text = ""
    if raw_bytes:
        sample = raw_bytes[:2_000_000]
        if len(raw_bytes) > 2_000_000:
            sample += raw_bytes[-400_000:]
        raw_text = sample.decode("latin-1", errors="ignore")

    return "\n".join(metadata), raw_text, "\n".join(software), exif_fields, png_text


def _camera_evidence(exif_fields):
    """Return (score, evidence_list) for camera-capture metadata."""
    evidence = []
    make = (exif_fields.get("Make") or "").strip()
    model = (exif_fields.get("Model") or "").strip()
    make_is_camera = bool(make) and make.lower() not in NON_CAMERA_MAKES

    if make_is_camera:
        evidence.append(("Camera make", make))
    if model and (make_is_camera or not make):
        evidence.append(("Camera model", model))
    if exif_fields.get("LensModel") or exif_fields.get("LensMake"):
        evidence.append(("Lens data", exif_fields.get("LensModel") or exif_fields.get("LensMake")))
    if exif_fields.get("DateTimeOriginal") or exif_fields.get("CreateDate"):
        evidence.append(("Capture date", exif_fields.get("DateTimeOriginal") or exif_fields.get("CreateDate")))

    exposure = [
        tag for tag in ("FNumber", "ExposureTime", "ISOSpeedRatings",
                        "PhotographicSensitivity", "FocalLength")
        if exif_fields.get(tag)
    ]
    if exposure:
        evidence.append(("Exposure settings", ", ".join(exposure)))

    if exif_fields.get("GPSLatitude") or exif_fields.get("GPSLongitude"):
        evidence.append(("GPS location", "present"))

    score = 0
    for label, _ in evidence:
        if label in ("Camera make", "Camera model"):
            score += 1
        else:
            score += 1
    return score, evidence


def _editor_evidence(software_text):
    lowered = software_text.lower()
    found = []
    for marker, label in EDITOR_MARKERS:
        if marker in lowered and label not in found:
            found.append(label)
    return found


# ---------------------------------------------------------------------------
# Pixel statistics (secondary signals only)
# ---------------------------------------------------------------------------

def _pixel_metrics(img):
    """Cheap, explainable statistics from a 512px copy of the image."""
    rgb = _to_rgb(img)
    rgb.thumbnail((512, 512), Image.Resampling.LANCZOS)
    arr = np.asarray(rgb, dtype=np.float32)
    if arr.size == 0:
        return {}

    gray = arr.mean(axis=2)
    gx = np.abs(np.diff(gray, axis=1))
    gy = np.abs(np.diff(gray, axis=0))
    grad = np.zeros_like(gray)
    grad[:-1, :-1] = (gx[:-1, :] + gy[:, :-1]) / 2.0

    lap = (-4.0 * gray[1:-1, 1:-1] + gray[:-2, 1:-1] + gray[2:, 1:-1]
           + gray[1:-1, :-2] + gray[1:-1, 2:])
    grad_inner = grad[1:-1, 1:-1]

    flat = grad_inner < 4.0
    flat_noise = float(np.std(lap[flat])) if int(flat.sum()) > 100 else -1.0
    smooth_fraction = float(np.mean(np.abs(lap) < 2.0))

    high = np.abs(lap)
    high_fraction = float(np.mean(high > 12.0))

    maximum = arr.max(axis=2)
    minimum = arr.min(axis=2)
    saturation = float(np.mean((maximum - minimum) / (maximum + 1e-6)))
    clipping = float(np.mean(maximum > 250.0))

    # Exact equality between neighbours is rare in photographs after even mild
    # compression, but common in flat graphics, screenshots and vector exports.
    same_right = float(np.mean(gray[:, 1:] == gray[:, :-1]))
    same_down = float(np.mean(gray[1:, :] == gray[:-1, :]))
    uniform_fraction = (same_right + same_down) / 2.0

    return {
        "flat_noise": flat_noise,
        "smooth_fraction": smooth_fraction,
        "edge_fraction": high_fraction,
        "saturation": saturation,
        "clipping": clipping,
        "uniform_fraction": uniform_fraction,
    }


def _texture_label(metrics):
    if not metrics:
        return "Texture not measured"
    noise = metrics.get("flat_noise", -1)
    smooth = metrics.get("smooth_fraction", 0)
    edge = metrics.get("edge_fraction", 0)
    if noise >= 0 and noise < 2.0 and smooth > 0.7:
        return "Very smooth, low-noise surfaces (weak AI signal)"
    if edge > 0.18:
        return "Busy, high-frequency detail (more typical of photos)"
    return "Mixed texture (not diagnostic)"


# ---------------------------------------------------------------------------
# Editable / non-editable check
# ---------------------------------------------------------------------------

def analyze_editability(img, filename, raw_bytes=None):
    """Describe how editable the file is, separating pixels from source layers."""
    raw = raw_bytes or b""
    sniffed = sniff_format(raw)
    pil_format = (getattr(img, "format", None) or "").upper()
    fmt = sniffed or pil_format or "UNKNOWN"
    display = _format_name(fmt)

    width = height = None
    mode = None
    frames = 1
    has_alpha = False
    has_exif = bool(img.info.get("exif")) if img is not None else False
    has_icc = bool(img.info.get("icc_profile")) if img is not None else False
    dpi = None
    if img is not None:
        width, height = img.size
        mode = img.mode
        try:
            frames = int(getattr(img, "n_frames", 1) or 1)
        except Exception:
            frames = 1
        has_alpha = img.mode in ("RGBA", "LA") or "transparency" in img.info
        dpi = img.info.get("dpi")

    animated = frames > 1 or _has_apng(raw)
    layered = fmt in LAYERED_FORMATS
    vector = fmt in VECTOR_FORMATS
    raster = fmt in RASTER_FORMATS

    if layered:
        verdict = "Editable — layered source file"
        note = ("Layers and masks are likely preserved. Open this file in "
                "Photoshop, Affinity Photo, GIMP or Krita for source-level edits.")
        score = 100
        confidence = 95
    elif vector:
        verdict = "Editable — vector source file"
        note = ("Shapes, paths and text objects can remain editable. Open it in "
                "Illustrator, Inkscape or Figma. Rasterising it will lose that.")
        score = 95
        confidence = 92
    elif animated:
        verdict = "Partly editable — animated raster"
        note = ("This is an animation, so each frame is pixel-editable but there "
                "are no layers. The editor processes the first frame only.")
        score = 70
        confidence = 90
    elif raster:
        verdict = "Pixel-editable — flattened raster"
        note = ("You can retouch, resize, recolour and filter every pixel, but "
                "text, shapes and layers are merged. Ask for the PSD/AI/SVG "
                "source if you need source-level editing.")
        score = 60 if has_alpha else 55
        confidence = 95
    else:
        verdict = "Could not inspect this file"
        note = ("The file signature is not a recognised image format, so the "
                "editability report is limited to what could be read.")
        score = 0
        confidence = 20

    details = [f"Detected format: {display}."]
    if width and height:
        details.append(f"Dimensions: {width} × {height} pixels.")
    if mode:
        details.append(f"Colour mode: {mode}.")
    if raster:
        details.append(f"Transparency: {'yes' if has_alpha else 'no'}.")
        details.append(f"Animation frames: {frames}.")
    details.append(f"EXIF metadata: {'present' if has_exif else 'not present'}.")
    details.append(f"ICC colour profile: {'present' if has_icc else 'not present'}.")
    if dpi:
        details.append(f"Stored DPI: {dpi}.")
    if fmt == "JPEG":
        details.append("Compression: lossy JPEG — repeated saves reduce quality.")
    elif fmt == "PNG":
        details.append("Compression: lossless PNG — pixels are preserved exactly.")

    if layered:
        layer_value, layer_ok = "Yes — layer stack", True
    elif vector:
        layer_value, layer_ok = "Yes — paths and objects", True
    else:
        layer_value, layer_ok = "No — flattened", False

    if layered or vector:
        text_value, text_ok = "Likely, if text was kept live", True
    elif animated:
        text_value, text_ok = "No — baked into frames", False
    else:
        text_value, text_ok = "No — baked into pixels", False

    axes = [
        {
            "label": "Pixel editing",
            "value": "Yes" if (raster or layered or vector) else "Unknown",
            "ok": bool(raster or layered or vector),
        },
        {"label": "Layer / object editing", "value": layer_value, "ok": layer_ok},
        {"label": "Text editing", "value": text_value, "ok": text_ok},
        {
            "label": "Original source",
            "value": "In this file" if (layered or vector) else "Not in this file",
            "ok": bool(layered or vector),
        },
    ]

    return {
        "kind": "editable",
        "verdict": verdict,
        "headline": verdict,
        "note": note,
        "details": details,
        "axes": axes,
        "score": score,
        "confidence": confidence,
        "confidence_label": "High" if confidence >= 80 else "Low",
        "format": display,
        "filename": filename,
        "animated": animated,
        "layered": layered,
        "vector": vector,
    }


# ---------------------------------------------------------------------------
# AI-image check
# ---------------------------------------------------------------------------

def detect_ai_indicators(img, filename, raw_bytes=None):
    """Return an explainable AI-origin report that can say "inconclusive"."""
    raw = raw_bytes or b""
    fmt = sniff_format(raw) or (getattr(img, "format", None) or "UNKNOWN").upper()
    display = _format_name(fmt)

    metadata_text, raw_text, software_text, exif_fields, png_text = _collect_metadata(
        img, raw, filename
    )
    lowered_raw = raw_text.lower()

    specific = _find_specific_markers(metadata_text)
    ambiguous = _find_ambiguous_markers(software_text)
    markers = sorted(set(specific.values()) | set(ambiguous.values()))
    param_hits = len(set(GENERATION_PARAM_RE.findall(metadata_text)))

    # --- Hard evidence -----------------------------------------------------
    hard_reasons = []
    hard_kind = None
    if ("trainedalgorithmicmedia" in lowered_raw
            or "compositewithtrainedalgorithmicmedia" in lowered_raw):
        hard_reasons.append("C2PA/IPTC provenance marks this as trained algorithmic media.")
        hard_kind = "generated"
    if specific:
        hard_reasons.append("Generative-tool metadata: " + ", ".join(sorted(set(specific.values()))) + ".")
        hard_kind = "generated"
    if not hard_kind and ambiguous:
        hard_reasons.append("AI tool named in the software/creator metadata: "
                            + ", ".join(sorted(set(ambiguous.values()))) + ".")
        hard_kind = "assisted"
    if not hard_kind and param_hits >= 2:
        hard_reasons.append("Prompt/seed/sampler parameter block embedded in the file.")
        hard_kind = "generated"

    # --- Camera / editor evidence -----------------------------------------
    camera_score, camera_fields = _camera_evidence(exif_fields)
    editors = _editor_evidence(software_text)

    # --- Pixel statistics --------------------------------------------------
    try:
        metrics = _pixel_metrics(img) if img is not None else {}
    except Exception:
        metrics = {}
    # Flat graphics, screenshots and vector exports are full of exactly equal
    # neighbours. Their smoothness is not evidence of a generative model.
    graphic_like = metrics.get("uniform_fraction", 0.0) > 0.6
    very_smooth = (
        bool(metrics)
        and not graphic_like
        and 0 <= metrics.get("flat_noise", 99) < 2.0
        and metrics.get("smooth_fraction", 0) > 0.72
    )

    # --- Secondary signals -------------------------------------------------
    substantive_metadata = bool(exif_fields or png_text or software_text.strip())
    stripped = not substantive_metadata
    width = height = None
    if img is not None:
        width, height = img.size
    gen_size = (width, height) in GENERATOR_SIZES if width and height else False
    gen_size_signal = gen_size and not graphic_like
    filename_generator = bool(filename and GENERATOR_FILENAME_RE.search(filename))
    screenshot_like = (
        fmt == "PNG"
        and bool(img is not None)
        and not exif_fields
        and bool(set(map(str.lower, img.info.keys())) & {"srgb", "gamma", "dpi"})
    )

    signals = []
    if hard_reasons:
        for reason in hard_reasons:
            signals.append({
                "label": "File metadata",
                "detail": reason,
                "direction": "ai",
                "strength": "strong",
            })
    if camera_fields:
        signals.append({
            "label": "Camera capture data",
            "detail": ", ".join(f"{name}: {value}" for name, value in camera_fields[:5]),
            "direction": "human",
            "strength": "strong" if camera_score >= 3 else "medium",
        })
    if editors:
        signals.append({
            "label": "Editor metadata",
            "detail": "Saved with " + ", ".join(editors) + ". This shows human editing, not the image's origin.",
            "direction": "human",
            "strength": "medium",
        })
    if filename_generator:
        signals.append({
            "label": "Filename",
            "detail": "The filename contains a generative-tool name. Treat this as a hint only.",
            "direction": "ai",
            "strength": "medium",
        })
    if gen_size_signal:
        signals.append({
            "label": "Generator output size",
            "detail": f"{width} × {height} is a standard output size for several generators.",
            "direction": "ai",
            "strength": "medium",
        })
    if very_smooth:
        signals.append({
            "label": "Surface statistics",
            "detail": "Flat areas have unusually little sensor noise. Some generated and heavily denoised images look like this.",
            "direction": "ai",
            "strength": "weak",
        })
    if stripped:
        signals.append({
            "label": "Metadata stripped",
            "detail": "No camera or software metadata survived. Social apps often remove it, so this proves nothing on its own.",
            "direction": "neutral",
            "strength": "weak",
        })
    if screenshot_like:
        signals.append({
            "label": "Screen capture / export",
            "detail": "PNG signature and colour chunks suggest a screen capture or exported graphic.",
            "direction": "neutral",
            "strength": "weak",
        })
    if metrics:
        signals.append({
            "label": "Texture",
            "detail": _texture_label(metrics),
            "direction": "neutral",
            "strength": "weak",
        })

    # --- Verdict -----------------------------------------------------------
    medium_ai = sum([
        bool(gen_size_signal),
        bool(very_smooth),
        bool(filename_generator),
    ])
    score = (
        (6.0 if hard_kind == "generated" else 4.0 if hard_kind == "assisted" else 0.0)
        + (2.0 if gen_size_signal else 0.0)
        + (1.5 if very_smooth else 0.0)
        + (1.0 if filename_generator else 0.0)
        + (0.5 if stripped else 0.0)
        + (0.5 if not exif_fields and not has_icc(img) else 0.0)
        + (0.5 if metrics.get("saturation", 0) > 0.5 else 0.0)
        - min(2.0, camera_score * 0.7)
        - (1.0 if editors else 0.0)
        - (0.5 if screenshot_like else 0.0)
    )

    if hard_kind == "generated":
        verdict = "ai"
        likelihood = "AI generation identified from file metadata"
        confidence = 97
        summary = ("The file itself names a generative tool or carries AI provenance. "
                   "This is the strongest evidence available, but metadata can be "
                   "edited, so treat it as very likely rather than absolutely certain.")
    elif hard_kind == "assisted":
        verdict = "likely_ai"
        likelihood = "AI-assisted editing detected"
        confidence = 80
        summary = ("Software metadata names an AI tool. The image may be a photo that "
                   "was partly AI-edited rather than fully generated.")
    elif camera_score >= 3:
        verdict = "camera"
        likelihood = "Camera-capture metadata found"
        confidence = min(95, 62 + camera_score * 6)
        summary = ("The file contains camera make/model, lens, exposure or GPS data. "
                   "Generative tools almost never write these fields, so this is "
                   "strong evidence of a camera capture (or a camera file edited later).")
    elif filename_generator and not camera_fields:
        verdict = "likely_ai"
        likelihood = "Likely AI-generated — filename and missing camera data"
        confidence = 70
        summary = ("The filename names a generative tool and there is no camera "
                   "metadata. Rename/re-export can remove both, so this is strong "
                   "but not conclusive.")
    elif medium_ai >= 2 and camera_score == 0:
        verdict = "possibly_ai"
        likelihood = "Possibly AI-generated — several weak signals agree"
        confidence = min(68, 50 + medium_ai * 6)
        summary = ("No metadata proves AI, but multiple independent statistical "
                   "signals point that way. This is a lean, not a finding.")
    elif camera_score >= 1:
        verdict = "likely_human"
        likelihood = "No strong AI evidence — some camera/editor data present"
        confidence = 68
        summary = ("Some capture or editor metadata is present and no AI marker was "
                   "found. The image may still have been AI-edited.")
    elif editors:
        verdict = "likely_human"
        likelihood = "No strong AI evidence — human editor metadata found"
        confidence = 62
        summary = ("The file was saved by a conventional editor and contains no AI "
                   "marker. It could still be an edited generated image.")
    else:
        verdict = "inconclusive"
        likelihood = "Inconclusive — not enough reliable evidence"
        confidence = 0
        lean = "ai" if score >= 3 else "human" if score <= -2 else "none"
        summary = ("The file lacks both AI markers and camera data, and the pixel "
                   "signals are too weak to decide. This is normal for images "
                   "downloaded from social apps.")

    if verdict == "inconclusive":
        confidence_label = "Not enough evidence"
    elif confidence >= 85:
        confidence_label = "High"
    elif confidence >= 65:
        confidence_label = "Medium"
    else:
        confidence_label = "Low"

    if verdict in ("ai", "likely_ai", "possibly_ai"):
        lean = "ai"
    elif verdict in ("camera", "likely_human"):
        lean = "human"
    elif verdict != "inconclusive":
        lean = "none"
    # ``lean`` is set inside the inconclusive branch for that case.

    lean_label = {
        "ai": "Weak lean toward AI",
        "human": "Weak lean toward a normal photo",
        "none": "No lean",
    }.get(lean, "No lean")

    details = [f"Detected format: {display}."]
    if width and height:
        details.append(f"Dimensions: {width} × {height} pixels.")
    if exif_fields:
        details.append(f"EXIF fields read: {len(exif_fields)}.")
    else:
        details.append("EXIF metadata: none readable.")
    if markers:
        details.append("Generative-tool names found: " + ", ".join(markers) + ".")
    if editors:
        details.append("Editor software: " + ", ".join(editors) + ".")
    if param_hits:
        details.append(f"Generation-parameter fields: {param_hits}.")

    return {
        "kind": "ai",
        "verdict": verdict,
        "likelihood": likelihood,
        "headline": likelihood,
        "summary": summary,
        "confidence": confidence,
        "confidence_label": confidence_label,
        "lean": lean,
        "lean_label": lean_label,
        "score": round(score, 2),
        "signals": signals,
        "markers": markers,
        "details": details,
        "texture": _texture_label(metrics),
        "texture_note": "Texture is shown for transparency and is never used to decide the verdict on its own.",
        "disclaimer": (
            "This is an explainable heuristic, not proof. It checks metadata "
            "signatures, camera/editor fields and statistical texture signals. "
            "No detector — including trained models — can guarantee zero errors, "
            "so weak evidence is reported as Inconclusive on purpose."
        ),
        "filename": filename,
        "format": display,
    }


# Backwards-compatible alias used by older imports.
analyze = detect_ai_indicators


def analyze_image(slug, img, filename, raw_bytes=None):
    """Dispatch an analysis slug to the right report."""
    if slug == "check_editable":
        return analyze_editability(img, filename, raw_bytes)
    if slug == "detect_ai":
        return detect_ai_indicators(img, filename, raw_bytes)
    if slug == "social_policy_check":
        from social_policy import analyze_social_policy
        return analyze_social_policy(img, filename, raw_bytes)
    raise ValueError(f"Unknown analysis feature: {slug}")
