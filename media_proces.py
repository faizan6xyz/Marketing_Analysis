from PIL import Image , ImageOps
import uuid
import subprocess
import json 
import os
MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"
MEDIA_DIR = "/media"
FFMPEG_THREADS = 2
NICE_LEVEL = "10"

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

def process_video(tmp_path,DURATION):
    probe = subprocess.run(["nice", "-n", str(NICE_LEVEL), "ffprobe", "-v", "error", "-probesize", "5M", "-analyzeduration", "2M", "-select_streams", "v:0", "-show_entries", "format=duration:stream=codec_type", "-of", "json", tmp_path], capture_output=True, text=True, timeout=15,)
    if probe.returncode != 0:
        raise ValueError("not a valid video file")
    info = json.loads(probe.stdout)
    streams = info.get("streams") or []
    if not streams:
        raise ValueError("no video stream found")
    try:
        duration = float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        duration = 0
    if duration <= 0 or duration > DURATION:
        raise ValueError(f"video duration must be under {DURATION} seconds")
    out_path = os.path.join(MEDIA_DIR, uuid.uuid4().hex + ".mp4")
    cmd = ["nice", "-n", str(NICE_LEVEL), "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", tmp_path, "-t", str(DURATION), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn", "-map_metadata", "-1", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-threads", str(FFMPEG_THREADS), "-x264-params", f"threads={FFMPEG_THREADS}:lookahead-threads=1:rc-lookahead=10", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-movflags", "+faststart", out_path,]
    try:
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120)
    except subprocess.TimeoutExpired:
        remove_files(out_path)
        raise ValueError("video processing timed out")
    if result.returncode != 0:
        remove_files(out_path)
        raise ValueError("video processing failed")
    return out_path

def remove_files(tmp_path):
    if tmp_path and os.path.exists(tmp_path):
        os.remove(tmp_path)