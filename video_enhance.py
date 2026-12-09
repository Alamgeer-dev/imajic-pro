"""Video enhancement helper.

Enhances video frame-by-frame using the existing image enhancement pipeline.
Requires OpenCV (cv2). Audio is preserved when ffmpeg is available; otherwise
the output is silent video.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from typing import Callable, Optional

import numpy as np
from PIL import Image

try:
    import cv2
    CV2_AVAILABLE = True
except ImportError:
    cv2 = None
    CV2_AVAILABLE = False

from enhancement import enhance_image, PRESETS


VIDEO_PRESETS = {
    "auto_retouch": "Auto Retouch",
    "clarity": "Clarity Boost",
    "restore": "Old Video Restore",
    "portrait": "Portrait Retouch",
}

VIDEO_MODES = {
    "original": {"label": "Original size (enhance only)", "target": None},
    "hd": {"label": "HD (1280p)", "target": 1280},
    "fullhd": {"label": "Full HD (1920p)", "target": 1920},
    "2k": {"label": "2K (2048p)", "target": 2048},
}


def _report(progress: Optional[Callable[[int, str], None]], percent: int, message: str) -> None:
    if progress:
        progress(max(0, min(100, int(percent))), message)


def _mux_audio(source_video: str, silent_video: str, output_video: str) -> bool:
    """Try to copy audio from source into the enhanced silent video using ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    cmd = [
        ffmpeg, "-y",
        "-i", silent_video,
        "-i", source_video,
        "-map", "0:v:0",
        "-map", "1:a?",
        "-c:v", "copy",
        "-c:a", "aac",
        "-shortest",
        "-movflags", "+faststart",
        output_video,
    ]
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        return proc.returncode == 0 and os.path.isfile(output_video) and os.path.getsize(output_video) > 0
    except Exception:
        return False


def enhance_video(
    input_path: str,
    output_path: str,
    *,
    preset: str = "auto_retouch",
    mode: str = "fullhd",
    strength: int = 100,
    max_seconds: float = 20.0,
    max_frames: int = 600,
    progress: Optional[Callable[[int, str], None]] = None,
) -> dict:
    """Enhance a video and write MP4 to output_path.

    Returns metadata dict. Raises RuntimeError on failure.
    """
    if not CV2_AVAILABLE:
        raise RuntimeError("Video enhancement requires OpenCV (cv2). Install opencv-python-headless.")

    if not os.path.isfile(input_path):
        raise RuntimeError("Input video not found.")

    preset = preset if preset in VIDEO_PRESETS else "auto_retouch"
    mode = mode if mode in VIDEO_MODES else "fullhd"
    strength = max(50, min(150, int(strength)))

    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError("Could not open video. Unsupported format or corrupted file.")

    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    if fps <= 1 or fps > 120:
        fps = 24.0
    src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)

    if src_w <= 0 or src_h <= 0:
        cap.release()
        raise RuntimeError("Could not read video dimensions.")

    # determine how many frames to process
    frames_by_time = int(max_seconds * fps)
    limit = max(1, min(max_frames, frames_by_time))
    if total_frames > 0:
        limit = min(limit, total_frames)

    target = VIDEO_MODES[mode]["target"]
    # Compute output size.
    out_w, out_h = src_w, src_h
    if target:
        long_edge = max(src_w, src_h)
        if long_edge < target:
            scale = target / float(long_edge)
            out_w = max(2, int(round(src_w * scale)))
            out_h = max(2, int(round(src_h * scale)))
        # keep even dimensions for codecs
    out_w += out_w % 2
    out_h += out_h % 2

    # Build enhancement settings from preset
    base = dict(PRESETS.get(preset, PRESETS["auto_retouch"])["settings"])
    # scale preset intensity by strength
    factor = strength / 100.0
    settings = {
        "mode": "2k" if (target and target >= 2048) else "2k",
        "preset": preset,
        "auto": True,
        "quality_mode": "fast",
        "sharpen": int(max(0, min(100, round(base.get("sharpen", 50) * factor)))),
        "denoise": int(max(0, min(100, round(base.get("denoise", 25) * factor)))),
        "skin": int(max(0, min(100, round(base.get("skin", 0) * factor)))),
        "clarity": int(max(0, min(100, round(base.get("clarity", 50) * factor)))),
        "vibrance": int(max(0, min(100, round(base.get("vibrance", 30) * factor)))),
        "warmth": int(max(-50, min(50, round(base.get("warmth", 0) * factor)))),
        "_explicit": ["sharpen", "denoise", "skin", "clarity", "vibrance", "warmth"],
    }

    # We'll handle sizing ourselves (enhance_image upscales to 2k/4k targets).
    # For video we want predictable output size, so we enhance at source/target then resize.
    # Use "original" enhancement mode via direct pipeline: run enhance_image with target matching desired.
    # Simpler: set mode based on target.
    # Use 2k enhancement path for speed/consistency; final output is resized to requested size.
    enhance_target_mode = "2k"
    settings["mode"] = enhance_target_mode
    # Auto-adjust only (no manual user tuning). Let enhancement auto logic decide details.
    settings["_explicit"] = []

    tmp_silent = output_path + ".silent.mp4"
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(tmp_silent, fourcc, fps, (out_w, out_h))
    if not writer.isOpened():
        # fallback codec
        fourcc = cv2.VideoWriter_fourcc(*"avc1")
        writer = cv2.VideoWriter(tmp_silent, fourcc, fps, (out_w, out_h))
    if not writer.isOpened():
        cap.release()
        raise RuntimeError("Could not create output video writer.")

    _report(progress, 2, f"Preparing video ({src_w}x{src_h}, {fps:.2f} fps)")

    processed = 0
    try:
        while processed < limit:
            ok, frame = cap.read()
            if not ok or frame is None:
                break

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb)

            # For "original" mode keep same size; for others target long edge.
            frame_settings = dict(settings)
            if target is None:
                # enhance without upscale: use target smaller than image so upscale is skipped
                frame_settings["mode"] = "2k"
                # We'll resize back to original after enhancement.
            # enhance_image clamps/upscales to target; we control final size after.
            enhanced = enhance_image(img, frame_settings, fast_preview=True)

            # Resize to desired output size.
            if enhanced.size != (out_w, out_h):
                enhanced = enhanced.resize((out_w, out_h), Image.Resampling.LANCZOS)

            out_frame = cv2.cvtColor(np.asarray(enhanced), cv2.COLOR_RGB2BGR)
            writer.write(out_frame)
            processed += 1

            if processed % 2 == 0 or processed == limit:
                pct = 5 + int((processed / max(1, limit)) * 90)
                _report(progress, pct, f"Enhancing frames {processed}/{limit}")
    finally:
        cap.release()
        writer.release()

    if processed == 0:
        if os.path.exists(tmp_silent):
            os.remove(tmp_silent)
        raise RuntimeError("No frames could be read from the video.")

    _report(progress, 96, "Finalizing video")

    # Try to mux audio from original
    muxed = _mux_audio(input_path, tmp_silent, output_path)
    if not muxed:
        # Use silent video as output
        if os.path.exists(output_path):
            os.remove(output_path)
        os.replace(tmp_silent, output_path)
    else:
        try:
            os.remove(tmp_silent)
        except Exception:
            pass

    _report(progress, 100, "Video enhancement complete")
    return {
        "frames_processed": processed,
        "fps": round(fps, 3),
        "source_width": src_w,
        "source_height": src_h,
        "output_width": out_w,
        "output_height": out_h,
        "preset": preset,
        "mode": mode,
        "audio_preserved": muxed,
        "limited": (total_frames > limit) if total_frames > 0 else False,
    }
