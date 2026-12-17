"""Small, stat-keyed media metadata cache used by gallery views."""

import json
import io
import os
import shutil
import subprocess
import threading
from fractions import Fraction
from pathlib import Path

from PIL import Image
from PIL import ImageOps


_CACHE = {}
_CACHE_LOCK = threading.Lock()
_CACHE_LIMIT = 4096


def _ffprobe_path():
    configured = os.getenv("RESOURCE_FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg"
    ffmpeg_path = shutil.which(configured) if not Path(configured).is_file() else configured
    if ffmpeg_path:
        sibling = Path(ffmpeg_path).with_name(f"ffprobe{Path(ffmpeg_path).suffix}")
        if sibling.is_file():
            return str(sibling)
    return shutil.which("ffprobe")


def _image_info(path):
    with Image.open(path) as image:
        image_format = (image.format or path.suffix.lstrip(".")).upper()
        width, height = image.size
        frame_count = getattr(image, "n_frames", 1)
        animated = bool(getattr(image, "is_animated", False) or frame_count > 1)
    return {
        "format": image_format,
        "width": width,
        "height": height,
        "frames": frame_count,
        "animated": animated,
        "fps": None,
        "duration_seconds": None,
        "codec": "",
    }


def _video_info(path):
    probe_path = _ffprobe_path()
    if not probe_path:
        return {}
    try:
        result = subprocess.run(
            [
                probe_path,
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,duration:format=duration",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode:
            return {}
        payload = json.loads(result.stdout or "{}")
        stream = (payload.get("streams") or [{}])[0]

        fps = None
        for rate in (stream.get("avg_frame_rate"), stream.get("r_frame_rate")):
            try:
                value = float(Fraction(rate))
                if value > 0:
                    fps = round(value, 3)
                    break
            except (TypeError, ValueError, ZeroDivisionError):
                continue

        duration = stream.get("duration") or payload.get("format", {}).get("duration")
        try:
            duration = round(float(duration), 2) if duration is not None else None
        except (TypeError, ValueError):
            duration = None
        return {
            "format": path.suffix.lstrip(".").upper(),
            "width": int(stream["width"]) if stream.get("width") else None,
            "height": int(stream["height"]) if stream.get("height") else None,
            "frames": None,
            "animated": False,
            "fps": fps,
            "duration_seconds": duration,
            "codec": str(stream.get("codec_name") or "").upper(),
        }
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return {}


def media_info(path, media_type):
    path = Path(path).resolve()
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = (str(path), stat.st_size, stat.st_mtime_ns, media_type)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            return dict(cached)

    try:
        info = _image_info(path) if media_type == "image" else _video_info(path)
    except Exception:
        info = {}

    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_LIMIT:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = dict(info)
    return info


def first_frame_jpeg(path):
    """Return a static JPEG preview for an animated or mislabeled image."""
    with Image.open(path) as opened:
        opened.seek(0)
        frame = ImageOps.exif_transpose(opened.copy()).convert("RGBA")
        background = Image.new("RGB", frame.size, (255, 255, 255))
        background.paste(frame, mask=frame.getchannel("A"))
        output = io.BytesIO()
        background.save(output, format="JPEG", quality=86, optimize=True)
        output.seek(0)
        return output
