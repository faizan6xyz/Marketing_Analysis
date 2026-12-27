from concurrent.futures import ThreadPoolExecutor
import uuid
import magic
import json
import logging
import os
import re
import tempfile
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import authnew as au
import database.UserDB as dbimp
import Drive.dep as dpp
import Gmail.Read_mails as gc
import Instagram.schedule_video as sccc
import limit as lmmm
import Whatsapp.new as whatt
# common mime types that can be send in the whatsapp and the gmail 
SHARED_MIME_TYPES = {"application/pdf","application/msword","application/vnd.openxmlformats-officedocument.wordprocessingml.document","application/vnd.ms-excel","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet","application/vnd.ms-powerpoint","application/vnd.openxmlformats-officedocument.presentationml.presentation","text/plain","image/jpeg","image/png", "audio/aac","audio/amr","audio/mpeg","audio/mp4","audio/ogg", "video/mp4","video/3gpp",}
SHARED_EXTENSIONS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".jpg", ".jpeg", ".png", ".aac", ".amr", ".mp3", ".m4a", ".ogg", ".opus", ".mp4", ".3gp"}
MAX_MEDIA_ITEMS = 3
MAX_TARGETS = 200
MAX_SIZE_BYTES = {"document": 25 * 1024 * 1024 ,"image": 5 * 1024 * 1024 ,"audio": 16 * 1024 * 1024 ,"video": 16 * 1024 * 1024 ,}
MIN_LEAD = timedelta(seconds=180)
MAX_LEAD = timedelta(hours=72)
PLATFORMS = ("gmail", "whatsapp")
SCHEDULE_DELIM = ",1234,+++x"
WA_ID_RE = re.compile(r"^\d{10,15}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
RESULT_TTL = 300
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
app.config["MAX_CONTENT_LENGTH"] = 62 * 1024 * 1024
app.url_map.strict_slashes = False  # avoids slash redirects on preflight
frontend = os.environ.get("front_end")
if not frontend:
    raise RuntimeError("front_end env var is not set")
CORS(app, origins=[frontend], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("campaign_api")
executor = ThreadPoolExecutor(max_workers=2)
limiter = Limiter(get_remote_address, app=app, default_limits=["60 per minute"])

def new_job():
    random_uuid = str(uuid.uuid4())
    dbimp.cache.set(random_uuid, json.dumps({"status": None, "state": "processing"}), ex=300)
    return random_uuid

def job_failed(random_uuid, error):
    dbimp.cache.set(random_uuid, json.dumps({"status": False, "state": "failed", "error": str(error)}), ex=RESULT_TTL)

def job_done(random_uuid, uploaded, failed, state="sent"):
    dbimp.cache.set(random_uuid, json.dumps({"status": True, "state": state, "uploaded": uploaded, "failed": failed}), ex=RESULT_TTL)

def parse_datetime(value, require_tz=True):
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if require_tz and dt.tzinfo is None:
        return None
    return dt

def media_category(mime: str) -> str:
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "document"

def is_shareable(mime: str, size_bytes: int) -> bool:
    return (mime in SHARED_MIME_TYPES and size_bytes <= MAX_SIZE_BYTES[media_category(mime)] )

def parse_json_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) else None

def personalize(body, name):
    return body.replace("{name}", name) if name else body

def _first(value):
    return value[0] if isinstance(value, (list, tuple)) else value

def _remove_files(paths):
    for p in paths:
        with suppress(OSError):
            os.remove(p)

def _get_account(table, user_id, account_id, select):
    rows = dbimp.select_rows(table, select=select, filters={"id": user_id, "account_id": account_id})
    return rows[0] if rows else None

def _ensure_wa_token(row, refresh):
    try:
        expiry = datetime.fromisoformat(row["token_expire"])
    except (TypeError, ValueError):
        return None
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if expiry - datetime.now(timezone.utc) < timedelta(days=2):
        return refresh() or None
    return row["access_token"]

def _clean_recipients(platform, raw_targets, raw_names):
    targets = parse_json_list(raw_targets)
    names = parse_json_list(raw_names)
    if not targets:
        logger.error("'target' must be a non-empty JSON list")
        return None , None
    if not names:
        logger.error("'name' must be a non-empty JSON list")
        return None , None
    if len(targets) != len(names):
        logger.error("'target' and 'name' must be the same length")
        return None , None
    if len(targets) > MAX_TARGETS:
        logger.error(f"'target' exceeds max of {MAX_TARGETS}")
        return None , None
    pattern = WA_ID_RE if platform == "whatsapp" else EMAIL_RE
    cleaned = {}
    invalid = []
    for t, n in zip(targets, names):
        t = t.strip() if isinstance(t, str) else t
        if not isinstance(t, str) or not pattern.match(t):
            invalid.append(t)
            continue
        key = t.lower() if platform == "gmail" else t
        cleaned.setdefault(key, (t, n if isinstance(n, str) else ""))
    if invalid:
        logger.error("invalid entries in 'target'", invalid=invalid[:10])
        return None , None
    return [v[0] for v in cleaned.values()], [v[1] for v in cleaned.values()]

def _save_uploads(saved_paths):
    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return [], []
    if len(files) > MAX_MEDIA_ITEMS:
        logger.error(f"too many media files (max {MAX_MEDIA_ITEMS})")
        return None , None
    media, failed = [], []
    for f in files:
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        mime = magic.from_buffer(f.stream.read(2048), mime=True)
        f.stream.seek(0)
        if not mime or not is_shareable(mime, size):
            logger.warning(f"rejected {f.filename!r}: mime={mime}, size={size}")
            failed.append({"filename": f.filename, "error": "unsupported file type or size"})
            continue
        suffix = os.path.splitext(f.filename)[1].lower()
        if suffix not in SHARED_EXTENSIONS:
            failed.append({"filename": f.filename, "error": "invalid extension"})
            continue
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp_path = tmp.name
                saved_paths.append(tmp_path)  # tracked before writing, so cleanup always sees it
                f.save(tmp)
        except Exception:
            logger.exception(f"failed to save {f.filename!r}")
            failed.append({"filename": f.filename, "error": "could not save file"})
            continue
        media.append({"path": tmp_path,"filename": f.filename,"mime_type": mime,"type": media_category(mime), })
    if not media and failed:
        logger.error("all file uploads failed")  # see note on `failed=` below
        return None , None
    return media, failed

def _send_gmail(service, targets, names, subject, body, media, random_uuid):
    paths = [m["path"] for m in media]
    labels = [m.get("filename") or os.path.basename(m["path"]) for m in media]
    sent = []
    failed = []
    for recipient, name in zip(targets, names):
        try:
            if paths:
                gc.send_message_with_attachments(service=service, to=recipient, subject=subject, body_text=body,attachment_paths=paths, attachment_labels=labels, name=name,)
            else:
                gc.send_message(service=service, to=recipient, subject=subject, body_text=body, name=name)
            sent.append( recipient)
        except Exception as e:
            logger.exception("campaign send failed for %s", recipient)
            failed.append( recipient)
    job_done(random_uuid, sent, failed,)
    return sent

def _send_whatsapp(account_id, access_token, targets, names, body, media, random_uuid):
    sent = []
    failed = []
    for recipient, name in zip(targets, names):
        try:
            whatt.send_whatsapp_message(PHONE_NUMBER_ID=account_id, ACCESS_TOKEN=access_token,recipient_number=recipient, message_body=personalize(body, name),)
            for m in media:
                whatt.send_whatsapp_media(PHONE_NUMBER_ID=account_id, ACCESS_TOKEN=access_token,recipient_number=recipient, msg_type=m["type"],path=m["path"], filename=m.get("filename"),)
            sent.append( recipient)
        except Exception as e:
            logger.exception("campaign send failed for %s", recipient)
            failed.append( recipient)
    return sent

def _finalize(account_id, platform, campaign_name, reply, subject, results):
    if not results:
        return 
    ts = datetime.now(timezone.utc).isoformat()
    try:
        sccc.inert_workflow(campaign_name, reply, subject)
        dpp.append_to_file(user_id=account_id, platform=platform, filename="campaigns.txt",data_to_append="\n".join(f"{r},{campaign_name},{ts},," for r in results),)
    except Exception:
        logger.exception("failed to record campaign %s", campaign_name)
        return None 
    return results

def _download_attachments(service, file_ids, paths):
    media = []
    for fid in file_ids:
        path, mimetype, name = dpp.download_drive_file_to_temp(service, fid)
        paths.append(path)  
        media.append({"path": path, "filename": name, "type": media_category(mimetype) })
    return media

def _scheduled_payload(text1, text3, file_id):
    raw = _first(text1)
    if isinstance(raw, str):
        raw = raw.split(SCHEDULE_DELIM, 1)[0]
    targets = json.loads(raw)
    body, names = json.loads(_first(text3))
    file_ids = json.loads(_first(file_id))
    return targets, body, names, file_ids

def upload_lategmail(account_id, text1, text2, text3, file_id, reply="", subject=""):
    targets, body, names, file_ids = _scheduled_payload(text1, text3, file_id)
    campaign_name = text2
    rows = dbimp.select_rows("gmail", select="id", filters={"account_id": account_id})
    if not rows:
        return False
    user_id = rows[0]["id"]
    paths = []
    try:
        gmail_service = gc.get_service_web(user_id, account_id)
        if not gmail_service:
            return False
        media = []
        if file_ids:
            media = _download_attachments(dpp.get_drive_service(user_id), file_ids, paths)
        results = _send_gmail(gmail_service, targets, names, campaign_name or "", body, media)
        return bool(_finalize(account_id, "gmail", campaign_name, reply, subject, results))
    finally:
        _remove_files(paths)

def upload_latewhat(account_id, text1, text2, text3, file_id, reply="", subject=""):
    targets, body, names, file_ids = _scheduled_payload(text1, text3, file_id)
    campaign_name = text2
    rows = dbimp.select_rows("whatsapp", select="id,access_token,token_expire", filters={"account_id": account_id})
    if not rows:
        return False
    row = rows[0]
    token = _ensure_wa_token(row, lambda: whatt.refresh_token_web(account_id, row["access_token"])) 
    if not token:
        return False
    paths = []
    try:
        media = []
        if file_ids:
            media = _download_attachments(dpp.get_drive_service(row["id"]), file_ids, paths)
        results = _send_whatsapp(account_id, token, targets, names, body, media)
        return bool(_finalize(account_id, "whatsapp", campaign_name, reply, subject, results))
    finally:
        _remove_files(paths)

def _schedule(user_id, platform, account_id, scheduled_time, targets, names,  body, campaign_name, reply, subject, media, random_uuid):
    account = _get_account(platform, user_id, account_id, "account_id,access_token")
    if not account:
        logger.error(f"{platform} account not connected", 401)
        return jsonify({"status" : False , "error" : "account invalidation "}) , 401
    drive_ids = []
    if media:
        service = dpp.get_drive_service(user_id)
        for m in media:
            name = os.path.basename(m.get("filename") or m["path"])
            fid, err = dpp.upload_path_to_drive(service, m["path"], name, m["mime_type"])
            if err is not None:
                logger.error(f"drive upload failed: {err}", 502)
            drive_ids.append(fid)
    sccc.insert_post(user_id=account["account_id"],scheduled_time=scheduled_time,access_token=account["access_token"],typeee="email_later" if platform == "gmail" else "message_later",text1=f"{json.dumps(targets)}{SCHEDULE_DELIM}{reply}{SCHEDULE_DELIM}{subject}",text2=campaign_name,text3=json.dumps([body, names]),media_id=json.dumps(drive_ids),)
    return jsonify({"status" : True,"account": account_id, "status": "scheduled", "scheduled_time": scheduled_time.isoformat()}), 200

def _publish_gmail(user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid):
    try:
        service = gc.get_service_web(user_id=user_id, account_id=account_id)
    except Exception:
        logger.exception("gmail service unavailable")
        service = None
        job_failed()
        return
    if not service:
        logger.error("not connected", 401, connect_url="/connect-gmail")
        job_failed()
        return
    results = _send_gmail(service, targets, names, campaign_name, body, media)
    sent = _finalize(account_id, "gmail", campaign_name, reply, subject, results)
    if sent:
        try:
            label_id = gc.get_or_create_label(service, campaign_name)
            gc.create_filter(service,{"query": "from:(" + " OR ".join(sent) + ")"},{"addLabelIds": [label_id], "removeLabelIds": []},)
        except Exception:
            logger.exception("failed to create label/filter for %s", campaign_name)
            job_failed()
            return
    return results

def _publish_whatsapp(token, user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid):
    row = _get_account("whatsapp", user_id, account_id, "access_token,account_id,token_expire")
    if not row:
        job_failed()
        logger.error("not connected", 401, connect_url="/connect-whatsapp")
        return
    access_token = _ensure_wa_token(row, lambda: whatt.refresh_token(token, row["account_id"], row["access_token"]))
    if not access_token:
        logger.error("token refresh failed, please reconnect WhatsApp", 502)
        job_failed()
        return
    results = _send_whatsapp(row["account_id"], access_token, targets, names, body, media)
    _finalize(row["account_id"], "whatsapp", campaign_name, reply, subject, results)
    return 

@app.route("/", methods=["POST"])
@limiter.limit("5 per minute")
def campaign():
    data = request.form
    token = request.cookies.get("token")
    if not token:
        logger.error("'token' is required")
        return jsonify({"success": False, "error": "session expire"}), 402
    platform = data.get("platform")
    platform = platform.strip().lower() if isinstance(platform, str) else None
    if platform not in PLATFORMS:
        logger.error("'platform' must be 'gmail' or 'whatsapp'")
        return jsonify({"success": False, "error": "invalid platform"}), 400
    auth = au.process(token=token)
    if not auth or not auth.get("status"):
        return jsonify({"status": "failed", "reason": (auth or {}).get("reason")}), 403
    user_id = auth.get("user_id")
    if not user_id or not dbimp.select_rows("users", select="user_id", filters={"user_id": user_id}):
        return jsonify({"status": False}), 403
    publish_now = str(data.get("publish")).strip().lower() == "true"
    scheduled_time = None
    if not publish_now:
        scheduled_time = parse_datetime(data.get("time"))
        if scheduled_time is None:
            logger.error("invalid or missing date/time")
            return jsonify({"success": False, "error": "invalid or missing date/time"}), 400
        now = datetime.now(timezone.utc)
        if not (now + MIN_LEAD <= scheduled_time <= now + MAX_LEAD):
            logger.error("invalid time for the posting")
            return jsonify({"success": False, "error": "timing is not good date/time"}), 400
    campaign_name = str(data.get("campaign_name") or "").strip()
    body = data.get("body")
    reply = data.get("reply") or ""
    subject = data.get("subject") or ""
    account_id = data.get("account_id")
    if not campaign_name:
        logger.error("'campaign_name' is required")
        return jsonify({"success": False, "error": "campaign name missing"}), 400
    if not isinstance(body, str) or not body.strip():
        logger.error("'body' is required")
        return jsonify({"success": False, "error": "body missing"}), 400
    if not account_id:
        logger.error("'account_id' is required")
        return jsonify({"success": False, "error": "accound name missing"}), 400
    targets, names = _clean_recipients(platform, data.get("target"), data.get("name"))
    if not lmmm.checkk(auth.get("token", token), user_id, datetime.now(timezone.utc).isoformat(), len(targets)):
        logger.error("limit has been reached")
        return jsonify({"success": False, "error": "limit is exceeded"}), 400
    saved_paths = []
    random_uuid = new_job()
    try:
        media, failed_uploads = _save_uploads(saved_paths)
        if not publish_now:
            return _schedule(user_id, platform, account_id, scheduled_time, targets, names,body, campaign_name, reply, subject, media,random_uuid)
        if platform == "whatsapp":
            for m in media:
                if m["type"] not in whatt.VALID_MEDIA_TYPES:
                    logger.error(f"media 'type' must be one of {sorted(whatt.VALID_MEDIA_TYPES)}")
                    return jsonify({"success": False, "error": "invalid file tyoe for whatsapp"}), 400 
            executor.submit(_publish_whatsapp,token, user_id, account_id, targets, names, campaign_name, body, reply, subject, media , random_uuid)
        if platform == "gmail":
            executor.submit(_publish_gmail,user_id, account_id, targets, names, campaign_name,body, reply, subject, media, random_uuid)
        return jsonify({"success": "added", "job_id": random_uuid,"files": media}), 200
    finally:
        _remove_files(saved_paths)

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5000)