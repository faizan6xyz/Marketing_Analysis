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
SHARED_MIME_TYPES = {"application/pdf", "application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "application/vnd.ms-excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "application/vnd.ms-powerpoint", "application/vnd.openxmlformats-officedocument.presentationml.presentation", "text/plain", "image/jpeg", "image/png", "audio/aac", "audio/amr", "audio/mpeg", "audio/mp4", "audio/ogg", "video/mp4", "video/3gpp",}
SHARED_EXTENSIONS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".jpg", ".jpeg", ".png", ".aac", ".amr", ".mp3", ".m4a", ".ogg", ".opus", ".mp4", ".3gp"}
MIME_ALIASES = { "audio/x-m4a": "audio/mp4", "audio/x-hx-aac-adts": "audio/aac", "audio/x-aac": "audio/aac", "audio/x-amr": "audio/amr", "application/ogg": "audio/ogg",}
CONTAINER_MIME_TYPES = {"application/zip": {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", }, "application/x-ole-storage": {".doc": "application/msword", ".xls": "application/vnd.ms-excel", ".ppt": "application/vnd.ms-powerpoint", },}
CONTAINER_MIME_TYPES["application/CDFV2"] = CONTAINER_MIME_TYPES["application/x-ole-storage"]
MAX_MEDIA_ITEMS = 3
MAX_TARGETS = 200
MAX_SIZE_BYTES = {"document": 25 * 1024 * 1024, "image": 5 * 1024 * 1024, "audio": 16 * 1024 * 1024, "video": 16 * 1024 * 1024}
MIN_LEAD = timedelta(seconds=180)
MAX_LEAD = timedelta(hours=72)
PLATFORMS = ("gmail", "whatsapp")
SCHEDULE_DELIM = ",1234,+++x"
WA_ID_RE = re.compile(r"^\d{10,15}$")
EMAIL_RE = re.compile(r"^[^@\s,()<>]+@[^@\s,()<>]+\.[^@\s,()<>]+$")
JOB_TTL = 3600
RESULT_TTL = 300
app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
app.config["MAX_CONTENT_LENGTH"] = 80 * 1024 * 1024
app.url_map.strict_slashes = False
frontend = os.environ.get("front_end")
if not frontend:
    raise RuntimeError("front_end env var is not set")
CORS(app, origins=[frontend], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("campaign_api")
executor = ThreadPoolExecutor(max_workers=2)
limiter = Limiter(get_remote_address, app=app, default_limits=["60 per minute"])

def error_response(message, code):
    logger.error(message)
    return jsonify({"success": False, "error": message}), code

def new_job():
    random_uuid = str(uuid.uuid4())
    dbimp.cache.set(random_uuid, json.dumps({"status": None, "state": "processing"}), ex=JOB_TTL)
    return random_uuid

def job_failed(random_uuid, error):
    dbimp.cache.set(random_uuid, json.dumps({"status": False, "state": "failed", "error": str(error)}), ex=RESULT_TTL)

def job_done(random_uuid, sent, failed):
    state = "sent" if sent else "failed"
    dbimp.cache.set(random_uuid, json.dumps({"status": bool(sent), "state": state, "uploaded": sent, "failed": failed}), ex=RESULT_TTL)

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

def media_category(mime):
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    return "document"

def normalize_mime(mime, suffix):
    mime = MIME_ALIASES.get(mime, mime)
    if suffix == ".txt" and mime.startswith("text/"):
        return "text/plain"
    if suffix == ".m4a" and mime == "video/mp4":
        return "audio/mp4"
    return CONTAINER_MIME_TYPES.get(mime, {}).get(suffix, mime)

def is_shareable(mime, size_bytes):
    return mime in SHARED_MIME_TYPES and 0 < size_bytes <= MAX_SIZE_BYTES[media_category(mime)]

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
    for path in paths:
        with suppress(OSError):
            os.remove(path)

def _get_account(table, user_id, account_id, select):
    rows = dbimp.select_rows(table, select=select, filters={"id": user_id, "account_id": account_id})
    return rows[0] if rows else None

def _ensure_wa_token(row, refresh):
    try:
        expiry = datetime.fromisoformat(str(row["token_expire"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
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
        return None, None, "'target' must be a non-empty JSON list"
    if not names:
        return None, None, "'name' must be a non-empty JSON list"
    if len(targets) != len(names):
        return None, None, "'target' and 'name' must be the same length"
    if len(targets) > MAX_TARGETS:
        return None, None, f"'target' exceeds max of {MAX_TARGETS}"
    pattern = WA_ID_RE if platform == "whatsapp" else EMAIL_RE
    cleaned = {}
    invalid = []
    for target, name in zip(targets, names):
        target = target.strip() if isinstance(target, str) else target
        if not isinstance(target, str) or not pattern.fullmatch(target):
            invalid.append(target)
            continue
        key = target.lower() if platform == "gmail" else target
        cleaned.setdefault(key, (target, name if isinstance(name, str) else ""))
    if invalid:
        logger.error("invalid entries in 'target': %s", invalid[:10])
        return None, None, "invalid entries in 'target'"
    return [v[0] for v in cleaned.values()], [v[1] for v in cleaned.values()], None

def _save_uploads(saved_paths):
    files = [f for f in request.files.getlist("file") if f and f.filename]
    if len(files) > MAX_MEDIA_ITEMS:
        return [], [{"filename": f.filename, "error": f"too many files (max {MAX_MEDIA_ITEMS})"} for f in files]
    media, failed = [], []
    for f in files:
        suffix = os.path.splitext(f.filename)[1].lower()
        if suffix not in SHARED_EXTENSIONS:
            failed.append({"filename": f.filename, "error": "invalid extension"})
            continue
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        mime = normalize_mime(magic.from_buffer(f.stream.read(8192), mime=True), suffix)
        f.stream.seek(0)
        if not is_shareable(mime, size):
            logger.warning("rejected %r: mime=%s, size=%s", f.filename, mime, size)
            failed.append({"filename": f.filename, "error": "unsupported file type or size"})
            continue
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                saved_paths.append(tmp.name)
                f.save(tmp)
        except Exception:
            logger.exception("failed to save %r", f.filename)
            failed.append({"filename": f.filename, "error": "could not save file"})
            continue
        media.append({"path": tmp.name, "filename": f.filename, "mime_type": mime, "type": media_category(mime)})
    return media, failed

def _send_gmail(service, targets, names, subject, body, media):
    paths = [m["path"] for m in media]
    labels = [m.get("filename") or os.path.basename(m["path"]) for m in media]
    sent, failed = [], []
    for recipient, name in zip(targets, names):
        try:
            if paths:
                gc.send_message_with_attachments(service=service, to=recipient, subject=subject, body_text=body, attachment_paths=paths, attachment_labels=labels, name=name)
            else:
                gc.send_message(service=service, to=recipient, subject=subject, body_text=body, name=name)
            sent.append(recipient)
        except Exception:
            logger.exception("campaign send failed for %s", recipient)
            failed.append(recipient)
    return sent, failed

def _send_whatsapp(account_id, access_token, targets, names, body, media):
    sent, failed = [], []
    for recipient, name in zip(targets, names):
        try:
            whatt.send_whatsapp_message(PHONE_NUMBER_ID=account_id, ACCESS_TOKEN=access_token, recipient_number=recipient, message_body=personalize(body, name))
            for m in media:
                whatt.send_whatsapp_media(PHONE_NUMBER_ID=account_id, ACCESS_TOKEN=access_token, recipient_number=recipient, msg_type=m["type"], path=m["path"], filename=m.get("filename"))
            sent.append(recipient)
        except Exception:
            logger.exception("campaign send failed for %s", recipient)
            failed.append(recipient)
    return sent, failed

def _finalize(account_id, platform, campaign_name, reply, subject, sent):
    if not sent:
        return
    ts = datetime.now(timezone.utc).isoformat()
    try:
        sccc.inert_workflow(campaign_name, reply, subject)
        lines = "\n".join(f"{r},{campaign_name},{ts},," for r in sent)
        dpp.append_to_file(user_id=account_id, platform=platform, filename="campaigns.txt", data_to_append=lines)
    except Exception:
        logger.exception("failed to record campaign %s", campaign_name)

def _download_attachments(service, file_ids, paths):
    media = []
    for file_id in file_ids:
        path, mimetype, name = dpp.download_drive_file_to_temp(service, file_id)
        paths.append(path)
        media.append({"path": path, "filename": name, "type": media_category(mimetype)})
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
    paths = []
    try:
        targets, body, names, file_ids = _scheduled_payload(text1, text3, file_id)
        campaign_name = text2 or ""
        rows = dbimp.select_rows("gmail", select="id", filters={"account_id": account_id})
        if not rows:
            return False
        user_id = rows[0]["id"]
        service = gc.get_service_web(user_id=user_id, account_id=account_id)
        if not service:
            return False
        media = _download_attachments(dpp.get_drive_service(user_id), file_ids, paths) if file_ids else []
        sent, _ = _send_gmail(service, targets, names, campaign_name, body, media)
        _finalize(account_id, "gmail", campaign_name, reply, subject, sent)
        _label_replies(service, campaign_name, sent)
        return bool(sent)
    except Exception:
        logger.exception("scheduled gmail campaign failed")
        return False
    finally:
        _remove_files(paths)

def upload_latewhat(account_id, text1, text2, text3, file_id, reply="", subject=""):
    paths = []
    try:
        targets, body, names, file_ids = _scheduled_payload(text1, text3, file_id)
        campaign_name = text2 or ""
        rows = dbimp.select_rows("whatsapp", select="id,access_token,token_expire", filters={"account_id": account_id})
        if not rows:
            return False
        row = rows[0]
        token = _ensure_wa_token(row, lambda: whatt.refresh_token_web(account_id, row["access_token"]))
        if not token:
            return False
        media = _download_attachments(dpp.get_drive_service(row["id"]), file_ids, paths) if file_ids else []
        sent, _ = _send_whatsapp(account_id, token, targets, names, body, media)
        _finalize(account_id, "whatsapp", campaign_name, reply, subject, sent)
        return bool(sent)
    except Exception:
        logger.exception("scheduled whatsapp campaign failed")
        return False
    finally:
        _remove_files(paths)

def _schedule(user_id, platform, account_id, scheduled_time, targets, names, body, campaign_name, reply, subject, media):
    columns = "account_id,access_token"
    account = _get_account(platform, user_id, account_id, columns)
    if not account:
        return error_response(f"{platform} account not connected", 401)
    drive_ids = []
    if media:
        service = dpp.get_drive_service(user_id)
        for m in media:
            name = os.path.basename(m.get("filename") or m["path"])
            file_id, err = dpp.upload_path_to_drive(service, m["path"], name, m["mime_type"])
            if err is not None or not file_id:
                logger.error("drive upload failed: %s", err)
                return error_response("attachment upload failed", 502)
            drive_ids.append(file_id)
    sccc.insert_post(
        user_id=account["account_id"], scheduled_time=scheduled_time, access_token=account["access_token"], typeee="email_later" if platform == "gmail" else "message_later", text1=f"{json.dumps(targets)}{SCHEDULE_DELIM}{reply}{SCHEDULE_DELIM}{subject}", text2=campaign_name, text3=json.dumps([body, names]), media_id=json.dumps(drive_ids), )
    return jsonify({"success": True, "status": "scheduled", "account": account_id, "scheduled_time": scheduled_time.isoformat()}), 200

def _label_replies(service, campaign_name, sent):
    if not sent:
        return
    try:
        label_id = gc.get_or_create_label(service, campaign_name)
        gc.create_filter(service, {"query": "from:(" + " OR ".join(sent) + ")"}, {"addLabelIds": [label_id], "removeLabelIds": []})
    except Exception:
        logger.exception("failed to create label/filter for %s", campaign_name)

def _publish_gmail(user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid):
    try:
        service = gc.get_service_web(user_id=user_id, account_id=account_id)
        if not service:
            job_failed(random_uuid, "gmail account not connected")
            return
        sent, failed = _send_gmail(service, targets, names, campaign_name, body, media)
        _finalize(account_id, "gmail", campaign_name, reply, subject, sent)
        _label_replies(service, campaign_name, sent)
        job_done(random_uuid, sent, failed)
    except Exception:
        logger.exception("gmail campaign failed")
        job_failed(random_uuid, "gmail campaign failed")
    finally:
        _remove_files([m["path"] for m in media])

def _publish_whatsapp(token, user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid):
    try:
        row = _get_account("whatsapp", user_id, account_id, "access_token,account_id,token_expire")
        if not row:
            job_failed(random_uuid, "whatsapp account not connected")
            return
        access_token = _ensure_wa_token(row, lambda: whatt.refresh_token(token, row["account_id"], row["access_token"]))
        if not access_token:
            job_failed(random_uuid, "token refresh failed, please reconnect WhatsApp")
            return
        sent, failed = _send_whatsapp(row["account_id"], access_token, targets, names, body, media)
        _finalize(row["account_id"], "whatsapp", campaign_name, reply, subject, sent)
        job_done(random_uuid, sent, failed)
    except Exception:
        logger.exception("whatsapp campaign failed")
        job_failed(random_uuid, "whatsapp campaign failed")
    finally:
        _remove_files([m["path"] for m in media])

@app.route("/", methods=["POST"])
@limiter.limit("5 per minute")
def campaign():
    data = request.form
    token = request.cookies.get("token")
    if not token:
        return error_response("session expired", 401)
    platform = str(data.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        return error_response("invalid platform", 400)
    auth = au.process(token=token)
    if not auth or not auth.get("status"):
        return jsonify({"success": False, "status": "failed", "reason": (auth or {}).get("reason")}), 403
    user_id = auth.get("user_id")
    if not user_id or not dbimp.select_rows("users", select="user_id", filters={"user_id": user_id}):
        return error_response("user not found", 403)
    publish_now = str(data.get("publish")).strip().lower() == "true"
    scheduled_time = None
    if not publish_now:
        scheduled_time = parse_datetime(data.get("time"))
        if scheduled_time is None:
            return error_response("invalid or missing date/time", 400)
        now = datetime.now(timezone.utc)
        if not (now + MIN_LEAD <= scheduled_time <= now + MAX_LEAD):
            return error_response("time must be between 3 minutes and 72 hours from now", 400)
    campaign_name = re.sub(r"[,\r\n]+", " ", str(data.get("campaign_name") or "")).strip()
    body = data.get("body")
    reply = data.get("reply") or ""
    subject = data.get("subject") or ""
    account_id = data.get("account_id")
    if not campaign_name:
        return error_response("campaign name missing", 400)
    if not isinstance(body, str) or not body.strip():
        return error_response("body missing", 400)
    if not account_id:
        return error_response("account id missing", 400)
    if SCHEDULE_DELIM in reply or SCHEDULE_DELIM in subject:
        return error_response("reply or subject contains a reserved sequence", 400)
    targets, names, problem = _clean_recipients(platform, data.get("target"), data.get("name"))
    if problem:
        return error_response(problem, 400)
    saved_paths = []
    handed_off = False
    try:
        media, rejected = _save_uploads(saved_paths)
        if rejected:
            return jsonify({"success": False, "error": "some files were rejected", "failed_files": rejected}), 400
        if platform == "whatsapp" and any(m["type"] not in whatt.VALID_MEDIA_TYPES for m in media):
            return error_response("invalid file type for whatsapp", 400)
        if not lmmm.checkk(auth.get("token", token), user_id, datetime.now(timezone.utc).isoformat(), len(targets)):
            return error_response("limit is exceeded", 429)
        if not publish_now:
            return _schedule(user_id, platform, account_id, scheduled_time, targets, names, body, campaign_name, reply, subject, media)
        random_uuid = new_job()
        if platform == "whatsapp":
            executor.submit(_publish_whatsapp, token, user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid)
        else:
            executor.submit(_publish_gmail, user_id, account_id, targets, names, campaign_name, body, reply, subject, media, random_uuid)
        handed_off = True
        return jsonify({"success": "added", "job_id": random_uuid,"files": media}), 200
    finally:
        if not handed_off:
            _remove_files(saved_paths)

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5000)