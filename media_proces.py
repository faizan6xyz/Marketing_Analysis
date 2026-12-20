import logging
import math
from PIL import Image , ImageOps
import uuid
import subprocess
import json 
import os
MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"
MEDIA_DIR = "/app/media"
FFMPEG_THREADS = 2
NICE_LEVEL = "10"
logger = logging.getLogger("media_process")

def process_photo(tmp_path):
    out_path = None
    try:
        img = Image.open(tmp_path)
        img.verify()
        img = Image.open(tmp_path)
        img = ImageOps.exif_transpose(img).convert("RGB")
        out_path = os.path.join(MEDIA_DIR, uuid.uuid4().hex + ".jpg")
        img.save(out_path, "JPEG", quality=90)
        return out_path
    except Exception:
        remove_files(out_path)
        return False

def process_video(tmp_path, max_duration):
    out_path = None
    try:
        probe = subprocess.run(["nice", "-n", str(NICE_LEVEL), "ffprobe", "-v", "error", "-probesize", "5M", "-analyzeduration", "2M", "-select_streams", "v:0", "-show_entries", "format=duration:stream=codec_type", "-of", "json", tmp_path], capture_output=True, text=True, timeout=15,)
        if probe.returncode != 0:
            logger.error("ffprobe failed for %s (code %s): %s", tmp_path, probe.returncode, (probe.stderr or "").strip())
            return None
        info = json.loads(probe.stdout)
        if not info.get("streams"):
            logger.error("No video stream found in %s", tmp_path)
            return None
        try:
            duration = float(info.get("format", {}).get("duration") or 0)
        except (ValueError, TypeError):
            logger.error("Invalid duration value for %s: %r", tmp_path, info.get("format", {}).get("duration"))
            return None
        if not math.isfinite(duration) or duration <= 0 or duration > max_duration:
            logger.error("Duration out of range for %s: %s (max allowed: %s)", tmp_path, duration, max_duration)
            return None
        out_path = os.path.join(MEDIA_DIR, uuid.uuid4().hex + ".mp4")
        cmd = ["nice", "-n", str(NICE_LEVEL), "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", tmp_path, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-map_metadata", "-1", "-vf", "scale='min(1080,iw)':-2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-threads", str(FFMPEG_THREADS), "-x264-params", "lookahead-threads=1:rc-lookahead=10", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", out_path,]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=120)
        if result.returncode != 0:
            logger.error("ffmpeg failed for %s (code %s): %s", tmp_path, result.returncode, (result.stderr or "").strip())
            remove_files(out_path)
            return None
        return out_path, duration
    except subprocess.TimeoutExpired as e:
        logger.error("Timeout while processing %s: %s timed out after %ss", tmp_path, e.cmd[2] if len(e.cmd) > 2 else e.cmd, e.timeout)
        if out_path:
            remove_files(out_path)
        return None
    except Exception:
        logger.exception("Unexpected error processing video %s", tmp_path)
        if out_path:
            remove_files(out_path)
        return None

def remove_files(tmp_path):
    if tmp_path and os.path.exists(tmp_path):
        os.remove(tmp_path)