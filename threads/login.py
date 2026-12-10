import media_proces as media
import json
import uuid
import database.UserDB as dbimp
import os
import re
import time
import requests
from urllib.parse import urlencode
from flask_cors import CORS
import limit as lmmm
from flask import Flask, request, jsonify, redirect
import tempfile
from datetime import datetime, timezone, timedelta
import Instagram.schedule_video as sccc
import Drive.dep as dpp
import logging
from flask_limiter import Limiter
import magic
from flask_limiter.util import get_remote_address
from concurrent.futures import ThreadPoolExecutor
import authnew as au
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("threads_api")
app = Flask(__name__)
frontend = os.environ.get("front_end")
homepage = os.environ.get("homepage")
if not frontend:
    logger.error("front_end env var is not set, CORS will block every origin")
CORS(app, origins=[frontend] if frontend else [], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
if not app.secret_key:
    logger.error("FLASK_SECRET_KEY is not set, using a temporary key (login state will break on restart / across workers)")
    app.secret_key = os.urandom(32).hex()
serializer = URLSafeTimedSerializer(app.secret_key)
limiter = Limiter(get_remote_address, app=app, default_limits=["60 per minute"])
app.config["MAX_CONTENT_LENGTH"] = 70 * 1024 * 1024
THREADS_TABLE_NAME = "threads"
THREADS_APP_ID = os.environ.get("Threads_app_id")
ALLOWED_MIME_TYPES = { "image" : {"image/jpeg","image/png","image/webp"}, "video" : {"video/mp4","video/quicktime",}}
executor = ThreadPoolExecutor(max_workers=4)
THREADS_API = "https://graph.threads.com/v1.0"
THREADS_APP_SECRET = os.environ.get("Threads_app_secrects")
MEDIA_EXTENSION = (".mp4", ".mov", ".avi", ".mkv", ".webm",".jpg", ".png",".jpeg")
THREADS_REDIRECT_URI = os.environ.get("THREADS_REDIRECT_URI")
BASE_URL = os.environ.get("BASE_URL")
MAX_FAILURE = 3
MEDIA_DIR = "/media"
FFMPEG_THREADS = 2
NICE_LEVEL = "10"
MAX_VIDEO_DURATION = 299
MAX_VIDEO_SIZE = 40 * 1024 * 1024
MAX_IMAGE_SIZE = 5 * 1024 * 1024
STATE_MAX_AGE = 600
REQ_TIMEOUT = 15
RESULT_TTL = 3600
THREADS_SCOPES = "threads_basic,threads_content_publish,threads_manage_insights,threads_manage_replies,threads_read_replies"
THREADS_AUTH_URL = "https://threads.net/oauth/authorize"
THREADS_TOKEN_URL = "https://graph.threads.net/oauth/access_token"
THREADS_EXCHANGE_URL = "https://graph.threads.net/access_token"
THREADS_API_BASE = "https://graph.threads.net/v1.0"
THREADS_REFRESH_URL = "https://graph.threads.net/refresh_access_token"
THREADS_ME_URL = "https://graph.threads.net/v1.0/me"

session = requests.Session()
_SECRET_RE = re.compile(r"(access_token|client_secret)=[^&\s'\"]+")

def _safe(e):
    return _SECRET_RE.sub(r"\1=***", str(e))

def new_job_id():
    return str(uuid.uuid4())

def set_processing(random_uuid):
    dbimp.cache.set(random_uuid, {"status": None, "state": "processing"}, ex=300)

def job_failed(random_uuid, error):
    dbimp.cache.set(random_uuid, {"status": False, "state": "failed", "error": str(error)}, ex=RESULT_TTL)

def job_done(random_uuid, uploaded, failed, state="published"):
    dbimp.cache.set(random_uuid, {"status": True, "state": state, "uploaded": uploaded, "failed": failed}, ex=RESULT_TTL)

def _finish(random_uuid, uploaded, failedd, publish_now):
    if not uploaded:
        job_failed(random_uuid, "posting failed for every account: " + "; ".join(f"{f['account']} ({f['reason']})" for f in failedd))
        return
    job_done(random_uuid, uploaded, failedd, state="published" if publish_now else "scheduled")

def cleanup_tmp(paths):
    for path in paths or []:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            logger.warning("could not remove temp file %s", path)

def delete_drive_urls(user_id, urls):
    urls = [u for u in urls if u]
    if not urls:
        return
    try:
        service = dpp.get_drive_service(user_id)
    except Exception as e:
        logger.error(f"unable to get the drive service for user {user_id} to delete the files: {e}")
        return
    if not service:
        return
    for url in urls:
        try:
            delete_file_id = dpp.extract_file_id(url)
            dpp.deleteFile(service, delete_file_id)
        except Exception as e:
            logger.error(f"unable to delete the file {url} from the drive for user {user_id}: {e}")

def _call(method, url, **kw):
    try:
        resp = session.request(method, url, timeout=REQ_TIMEOUT, **kw)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as e:
        body = e.response.text[:300] if e.response is not None else ""
        status = e.response.status_code if e.response is not None else "?"
        logger.error("threads api %s %s failed: %s %s", method.upper(), url.split("?")[0], status, _safe(body))
    except Exception as e:
        logger.error("threads api %s %s failed: %s", method.upper(), url.split("?")[0], _safe(e))
    return None

def tokenmultiple(account_ids):
    access_tokens = []
    if not account_ids or not isinstance(account_ids, list):
        logger.error(f"invalid account_ids: {account_ids}")
        return access_tokens
    for account_id in account_ids:
        token = None
        try:
            rows = dbimp.select_rows(THREADS_TABLE_NAME, select="access_token,token_expire", filters={"account_id": account_id}) if account_id else None
            if not rows:
                logger.error(f"no token found for account_id {account_id}")
            else:
                expire = rows[0]["token_expire"]
                if isinstance(expire, str):
                    expire = datetime.fromisoformat(expire.replace("Z", "+00:00"))
                if expire.tzinfo is None:
                    expire = expire.replace(tzinfo=timezone.utc)
                if expire > datetime.now(timezone.utc) + timedelta(minutes=3):
                    token = rows[0]["access_token"]
                else:
                    logger.info(f"refreshing token for account_id {account_id}")
                    token = _refresh(rows[0]["token_expire"], rows[0]["access_token"], {"account_id": account_id})
        except Exception:
            logger.exception(f"failed to get token for account_id {account_id}")
        access_tokens.append(token)
    return access_tokens

def _aware(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

def _refresh(expire, access, filters):
    expire = _aware(expire)
    if expire is None or expire - datetime.now(timezone.utc) >= timedelta(days=1):
        return access
    data = _call("get", THREADS_REFRESH_URL, params={"grant_type": "th_refresh_token", "access_token": access})
    if not data or not data.get("access_token"):
        logger.error("threads token refresh failed for %s, keeping the old token", filters)
        return access
    new_access = data["access_token"]
    new_expiry = datetime.now(timezone.utc) + timedelta(seconds=data.get("expires_in", 5184000))
    try:
        dbimp.update_rows( THREADS_TABLE_NAME, { "access_token": new_access, "token_expire": new_expiry.isoformat(), }, filters=filters, )
        logger.info("threads token refreshed for %s", filters)
    except Exception as e:
        logger.error("Failed to persist refreshed Threads token for %s: %s", filters, e)
    return new_access

def refresh_threads_token(expire, access, token, user_id, username):
    return _refresh(expire, access, {"username": username, "id": user_id})

def is_iso_datetime(value):
    try:
        datetime.fromisoformat(value)
        return True
    except (ValueError, TypeError):
        return False

def refresh_threads_tokenww(expire, access, thread_user_id):
    if not expire or not is_iso_datetime(expire) :
        expire = datetime.now(timezone.utc).isoformat()
    return _refresh(expire, access, {"account_id": thread_user_id})

def parse_aware_timestamp(timestamp: str) -> datetime:
    try:
        dt = datetime.fromisoformat(timestamp)
    except (ValueError, TypeError):
        logger.error("invalid timestamp %r", timestamp)
        return None
    if dt.tzinfo is None:
        logger.error("Timestamp '%s' has no timezone offset", timestamp)
        return None
    return dt.astimezone(timezone.utc)

def add_post_jobs(threads_user_id, access_token, thread_id, typee, comment, message):
    xcccc(threads_user_id, access_token, thread_id, typee)
    if comment and message:
        try:
            sccc.inert_workflow(thread_id, message, comment)
        except Exception as e:
            logger.error("unable to add the comment workflow for %s: %s", thread_id, e)

def _skipped(names, index):
    return [{"account": skipped, "reason": "skipped after too many failures"} for skipped in names[index:]]

def process_threads_carousel(names, access_tokens, threads_user_ids, items, text, publish_now, timee, comment, message, user_id):
    uploaded = []
    failedd = []
    failures = 0
    for index, (name, access_token, threads_user_id) in enumerate(zip(names, access_tokens, threads_user_ids)):
        if failures >= MAX_FAILURE:
            logger.error(f"max failure for the {user_id}")
            failedd.extend(_skipped(names, index))
            break
        creation_id = create_threads_carousel(access_token, threads_user_id, items, caption=text)
        if not creation_id:
            logger.error("failed to create carousel container for %s", threads_user_id)
            failures += 1
            failedd.append({"account": name, "reason": "failed to create the carousel"})
            continue
        if not wait_for_threads_container(access_token, creation_id, timeout=120):
            logger.error("carousel container %s failed to reach FINISHED state", creation_id)
            failures += 1
            failedd.append({"account": name, "reason": "carousel did not finish processing"})
            continue
        if not publish_now:
            try:
                sccc.insert_time(threads_user_id, creation_id, timee, access_token)
                uploaded.append(name)
            except Exception as e:
                logger.error("unable to schedule carousel %s: %s", creation_id, e)
                failures += 1
                failedd.append({"account": name, "reason": f"unable to schedule: {e}"})
            continue
        thread_id = publish_threads_container(access_token, threads_user_id, creation_id)
        if not thread_id:
            logger.error("failed to publish carousel thread for %s", threads_user_id)
            failures += 1
            failedd.append({"account": name, "reason": "failed to publish the carousel"})
            continue
        uploaded.append(name)
        add_post_jobs(threads_user_id, access_token, thread_id, "carousel1", comment, message)
    return uploaded, failedd

def process_threads_text_posts(names, access_tokens, threads_user_ids, publish_now, timee, text, comment, message, user_id, tpyee, image_url=None, video_url=None):
    neww = datetime.now(timezone.utc) + timedelta(hours=24)
    newww = datetime.now(timezone.utc) + timedelta(hours=72)
    tpyee = (tpyee or "text").lower()
    deletefile_url = None
    if tpyee == "image":
        deletefile_url = image_url
        media_id = image_url
    elif tpyee == "video":
        media_id = video_url
        deletefile_url = video_url
    else:
        media_id = None
    later = (not publish_now) and timee > neww and timee < newww
    uploaded = []
    failedd = []
    failures = 0
    for index, (name, access_token, threads_user_id) in enumerate(zip(names, access_tokens, threads_user_ids)):
        if failures >= MAX_FAILURE:
            logger.error(f"max failure for the {user_id}")
            failedd.extend(_skipped(names, index))
            break
        if not access_token :
            logger.error(f"no access token for the user {threads_user_id}")
            failures += 1
            failedd.append({"account": name, "reason": "no access token"})
            continue
        if later:
            try:
                sccc.insert_post( user_id=threads_user_id, scheduled_time=timee, access_token=access_token, typeee=f"{tpyee}_later1", text1=f"{comment},1234,+++x{message}", text2=user_id, text3=text, media_id=media_id)
                uploaded.append(name)
            except Exception as e:
                failures += 1
                logger.error("unable to add the later job for %s: %s", threads_user_id, e)
                failedd.append({"account": name, "reason": f"unable to schedule: {e}"})
            continue
        thread_id = _publish_threads_post(publish_now, timee, access_token, threads_user_id, tpyee, text=text, image_url=image_url if image_url else None, video_url=video_url if video_url else None)
        if not thread_id:
            failures += 1
            failedd.append({"account": name, "reason": "failed to create or publish the post"})
            continue
        uploaded.append(name)
        if publish_now:
            add_post_jobs(threads_user_id, access_token, thread_id, f"{tpyee}1", comment, message)
    if deletefile_url and (not later or not uploaded):
        delete_drive_urls(user_id, [deletefile_url])
    return uploaded, failedd

def send_message(text, access_token, threads_user_id, reply_to_id=None):
    container_params = {"media_type": "TEXT", "text": text, "access_token": access_token}
    if reply_to_id:
        container_params["reply_to_id"] = reply_to_id
    container_resp = session.post(f"{THREADS_API}/{threads_user_id}/threads", params=container_params, timeout=15)
    if container_resp.status_code != 200:
        return {"success": False, "error": container_resp.json(), "stage": "create_container"}
    creation_id = container_resp.json().get("id")
    if not creation_id:
        return {"success": False, "error": container_resp.json(), "stage": "no_creation_id"}
    publish_resp = session.post(f"{THREADS_API}/{threads_user_id}/threads_publish", params={"creation_id": creation_id, "access_token": access_token}, timeout=15)
    if publish_resp.status_code != 200:
        return {"success": False, "error": publish_resp.json(), "stage": "publish"}
    return {"success": True, "data": publish_resp.json()}

def get_thread_metrics_csv(user_id: str, media_id: str, access_token: str) -> str:
    access_token = refresh_threads_tokenww(None, access_token, user_id)
    insight_metrics = ["views", "likes", "replies", "reposts", "quotes", "shares"]
    media_resp = _call("get", f"{THREADS_API_BASE}/{media_id}/insights", params={"metric": ",".join(insight_metrics), "access_token": access_token,},)
    if media_resp is None:
        logger.error("Unable to fetch metrics for %s", media_id)
        return None
    metrics = {m: 0 for m in insight_metrics}
    for entry in media_resp.get("data", []):
        name = entry.get("name")
        values = entry.get("values", [])
        if name in metrics and values:
            metrics[name] = values[0].get("value", 0)
        elif name in metrics:
            metrics[name] = (entry.get("total_value") or {}).get("value", 0)
    info_resp = _call("get", f"{THREADS_API_BASE}/{media_id}", params={"fields": "timestamp,thumbnail_url", "access_token": access_token,},) or {}
    timestamp = info_resp.get("timestamp", "")
    thumbnail_url = info_resp.get("thumbnail_url", "")
    posted = ""
    return (f"{media_id},"f"{metrics['views']},"f"{metrics['likes']},"f"{metrics['replies']},"f"{metrics['reposts']},"f"{metrics['quotes']},"f"{metrics['shares']},"f"{timestamp},"f"{thumbnail_url},"f"{posted}")

def xcccc(user_id, access_token, media_id, typee):
    now = datetime.now(timezone.utc)
    for i in range(7):
        timesss = (now + timedelta(days=(i))).isoformat()
        try:
            sccc.insert__story1(user_id, timesss, access_token, media_id, typee)
        except Exception as e:
            logger.error("unable to add metrics job day %s for %s: %s", i, media_id, e)

def get_all_threads_media(access_token, account_id, page_size=100):
    media = []
    url = f"{THREADS_API_BASE}/{account_id}/threads"
    params = { "fields": "id,text,timestamp,permalink,media_type,media_url", "limit": page_size, "access_token": access_token, }
    while url:
        data = _call("get", url, params=params)
        if data is None:
            break
        media.extend(data.get("data", []))
        url = data.get("paging", {}).get("next")
        params = None
    return media

def parse_datetime(value: str, require_tz: bool = True):
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if require_tz and dt.tzinfo is None:
        return None
    return dt

def get_threads_insights(access_token, media_ids, metric_types="views,likes,replies,reposts,quotes,shares"):
    def one(media_id):
        resp = _call("get", f"{THREADS_API_BASE}/{media_id}/insights", params={"metric": metric_types, "access_token": access_token})
        if resp is None:
            return media_id, {}
        return media_id, {m["name"]: (m.get("values") or [{}])[0].get("value") for m in resp.get("data", [])}
    if not media_ids:
        return {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        return dict(pool.map(one, media_ids))

def _publish_threads_post(publish, timee, access_token, threads_user_id, media_type, text, image_url=None, video_url=None):
    creation_id = create_threads_container( access_token, threads_user_id, media_type, text=text, image_url=image_url if image_url else None, video_url=video_url if video_url else None )
    if not creation_id:
        logger.error("failed to create container for %s", threads_user_id)
        return None
    if not wait_for_threads_container(access_token, creation_id, timeout=120 if media_type.upper() == "VIDEO" else 30):
        logger.error("container %s failed to reach FINISHED state", creation_id)
        return None
    if publish:
        thread_id = publish_threads_container(access_token, threads_user_id, creation_id)
        if not thread_id:
            logger.error("failed to publish thread for %s", threads_user_id)
        return thread_id
    try:
        sccc.insert_time(threads_user_id, creation_id, timee, access_token)
    except Exception as e:
        logger.error("unable to schedule container %s: %s", creation_id, e)
        return None
    return creation_id

def create_threads_container( access_token, threads_user_id, media_type, text=None, image_url=None, video_url=None, children_ids=None, is_carousel_item=False,):
    media_type = str(media_type or "").upper()
    valid_types = {"TEXT", "IMAGE", "VIDEO", "CAROUSEL"}
    if media_type not in valid_types:
        logger.error("media_type must be one of %s, got %r", valid_types, media_type)
        return None
    data = {"access_token": access_token}
    if media_type == "TEXT":
        if not text or not text.strip():
            logger.error("text is required for TEXT posts")
            return None
        data["media_type"] = "TEXT"
        data["text"] = text
    elif media_type == "IMAGE":
        if not image_url:
            logger.error("image_url is required for IMAGE posts")
            return None
        data["media_type"] = "IMAGE"
        data["image_url"] = image_url
        if text:
            data["text"] = text
        if is_carousel_item:
            data["is_carousel_item"] = "true"
    elif media_type == "VIDEO":
        if not video_url:
            logger.error("video_url is required for VIDEO posts")
            return None
        data["media_type"] = "VIDEO"
        data["video_url"] = video_url
        if text:
            data["text"] = text
        if is_carousel_item:
            data["is_carousel_item"] = "true"
    elif media_type == "CAROUSEL":
        if not children_ids or len(children_ids) < 2:
            logger.error("CAROUSEL requires at least 2 children_ids")
            return None
        if len(children_ids) > 20:
            logger.error("CAROUSEL supports at most 20 items")
            return None
        data["media_type"] = "CAROUSEL"
        data["children"] = ",".join(children_ids)
        if text:
            data["text"] = text
    resp = _call("post", f"{THREADS_API_BASE}/{threads_user_id}/threads", data=data)
    return resp.get("id") if resp else None

def create_threads_carousel(access_token, threads_user_id, items, caption=None):
    if not isinstance(items, list) or len(items) < 2 or len(items) > 20:
        logger.error("carousel requires between 2 and 20 items")
        return None
    child_ids = []
    for item in items:
        if not isinstance(item, dict):
            logger.error("bad carousel item %r", item)
            continue
        itype = str(item.get("type") or "").upper()
        child_id = create_threads_container( access_token, threads_user_id, media_type=itype, image_url=item.get("url") if itype == "IMAGE" else None, video_url=item.get("url") if itype == "VIDEO" else None, is_carousel_item=True, )
        if not child_id:
            logger.error("failed to create carousel child for %s", item)
            continue
        if itype == "VIDEO" and not wait_for_threads_container(access_token, child_id, timeout=120):
            logger.error("carousel video child %s did not finish", child_id)
            continue
        child_ids.append(child_id)
    if len(child_ids) < 2:
        logger.error("carousel has only %s valid children, need at least 2", len(child_ids))
        return None
    return create_threads_container( access_token, threads_user_id, media_type="CAROUSEL", text=caption, children_ids=child_ids, )

def publish_threads_container(access_token, threads_user_id, creation_id):
    resp = _call("post", f"{THREADS_API_BASE}/{threads_user_id}/threads_publish", data={ "creation_id": creation_id, "access_token": access_token, }, )
    return resp.get("id") if resp else None

def publish_threads_container_sc(access_token, threads_user_id, creation_id):
    access_token = refresh_threads_tokenww(None, access_token, threads_user_id)
    return publish_threads_container(access_token, threads_user_id, creation_id)

def wait_for_threads_container(access_token, creation_id, timeout=30, interval=2):
    deadline = time.time() + timeout
    api_errors = 0
    while time.time() < deadline:
        info = _call("get", f"{THREADS_API_BASE}/{creation_id}", params={"fields": "status,error_message", "access_token": access_token}, )
        if info is None:
            api_errors += 1
            if api_errors >= 3:
                return False
        else:
            api_errors = 0
            status = info.get("status")
            if status == "FINISHED":
                return True
            if status in ("ERROR", "EXPIRED"):
                logger.error("container %s %s: %s", creation_id, status, info.get("error_message"))
                return False
        time.sleep(interval)
    logger.error("container %s did not finish processing in time", creation_id)
    return False

def get_access_token_by_username(token, user_id, username):
    try:
        rows = dbimp.select_rows( THREADS_TABLE_NAME, select="account_id,access_token,token_expire", filters={"id": user_id, "username": username} )
    except Exception as e:
        logger.error("db error while reading threads account %s: %s", username, e)
        return None, None, (jsonify({"error": "unable to read the account"}), 500)
    if not rows:
        return None, None, (jsonify({"error": "no threads account linked for this username"}), 404)
    row = rows[0]
    account_id = row["account_id"]
    access_token = row["access_token"]
    token_expiry = _aware(row["token_expire"])
    if not access_token or not token_expiry:
        return None, None, (jsonify({"error": "missing access_token"}), 400)
    if token_expiry <= datetime.now(timezone.utc):
        return None, None, (jsonify({"error": "threads token expired, please reconnect"}), 401)
    access_token = refresh_threads_token(token_expiry, access_token, token, user_id, username)
    return access_token, account_id, None

def _authenticate(data, tokench):
    usernames = data.getlist("username") if hasattr(data, "getlist") else data.get("username")
    if isinstance(usernames, str):
        usernames = [usernames]
    if not usernames or not isinstance(usernames, list):
        return None, None, None, (jsonify({"error": "username is required"}), 400), None, None
    usernames = list(dict.fromkeys(usernames))
    text = data.get("text", "")
    if not tokench["status"]:
        return None, None, None, (jsonify({"status": "failed", "reason": tokench["reason"]}), 200), None, None
    user_id = tokench["user_id"]
    now = datetime.now(timezone.utc).isoformat()
    try:
        allowed = lmmm.checkk(tokench["token"], user_id, now, len(usernames))
    except Exception as e:
        logger.error("limit check failed for %s: %s", user_id, e)
        return None, None, None, (jsonify({"error": "unable to check the limit"}), 500), None, None
    if not allowed:
        return None, None, None, (jsonify({"error": "limit has been reached"}), 400), None, None
    access_tokens = []
    threads_user_ids = []
    names = []
    skipped = []
    last_err = None
    for username in usernames:
        access_token, threads_user_id, err = get_access_token_by_username(tokench["token"], user_id, username)
        if err:
            logger.error("skipping %s for user %s", username, user_id)
            last_err = err
            skipped.append({"account": username, "reason": err[0].get_json().get("error", "token error")})
            continue
        access_tokens.append(access_token)
        threads_user_ids.append(threads_user_id)
        names.append(username)
    if not access_tokens:
        return None, None, None, last_err, None, None
    return access_tokens, threads_user_ids, text, None, names, skipped

def _resolve_time(publish_now, timee_raw):
    if publish_now:
        return datetime.now(timezone.utc), None
    timee = parse_datetime(timee_raw)
    if timee is None:
        return None, (jsonify({"error": "invalid type or missing date/time"}), 400)
    now = datetime.now(timezone.utc)
    lb = now + timedelta(minutes=5)
    up = now + timedelta(hours=72)
    if timee < lb or timee > up:
        return None, (jsonify({"error": "invalid time for the posting"}), 400)
    return timee, None

@app.route("/auth/login", methods=["POST"])
def threads_login():
    token = request.cookies.get("token")
    tokench = au.process(token=token)
    if not tokench["status"]:
        return jsonify({"status": "failed", "reason": tokench["reason"]}), 403
    user_id = tokench["user_id"]
    state = serializer.dumps({"user_id": user_id})
    params = {"response_type": "code","client_id": THREADS_APP_ID,"redirect_uri": THREADS_REDIRECT_URI,"scope": THREADS_SCOPES,"state": state, }
    auth_url = THREADS_AUTH_URL + "?" + urlencode(params)
    return jsonify({"auth_url": auth_url}) , 200

def store_threads_account(token, user_id, access_token, username, account_id, timestamp, expire):
    values = {"access_token": access_token, "timestamp": timestamp, "token_expire": expire, "username": username,  "account_id": account_id, }
    existing = dbimp.select_rows(THREADS_TABLE_NAME, select="account_id", filters={"id": user_id, "account_id": account_id})
    if existing:
        dbimp.update_rows( THREADS_TABLE_NAME, values, filters={"id": user_id, "account_id": account_id}, )
    else:
        dbimp.insert_rows( THREADS_TABLE_NAME, {**values, "id": user_id} )
    dbimp.update_rows("users",{"threads":True},{"user_id":user_id})

def clean(value):
    return (value or "").split("#", 1)[0].strip()

@app.route("/auth/callback", methods=["GET"])
def threads_callback():
    code = clean(request.args.get("code"))
    state = clean(request.args.get("state"))
    if not code or not state:
        return jsonify({"error": "missing code or state"}), 400
    try:
        state_data = serializer.loads(state, max_age=STATE_MAX_AGE)
    except SignatureExpired:
        return jsonify({"error": "state expired, please reconnect"}), 400
    except BadSignature:
        return jsonify({"error": "invalid state"}), 400
    user_id = state_data.get("user_id")
    if not user_id:
        return jsonify({"error": "invalid state payload"}), 400
    expiry_ts = datetime.now(timezone.utc) + timedelta(hours=1)
    try:
        token = au.jsonspoof(user_id=user_id, timestamp=expiry_ts)
    except Exception as e:
        logger.error("unable to build the session token for %s: %s", user_id, e)
        return jsonify({"error": "internal error"}), 500
    short_resp = _call("post", THREADS_TOKEN_URL, data={ "client_id": THREADS_APP_ID, "client_secret": THREADS_APP_SECRET, "grant_type": "authorization_code", "redirect_uri": THREADS_REDIRECT_URI, "code": code, },) or {}
    short_lived_token = short_resp.get("access_token")
    threads_user_id = short_resp.get("user_id")
    if not short_lived_token:
        logger.error("threads token exchange failed for user %s", user_id)
        return jsonify({"error": "token exchange failed"}), 400
    exchange_resp = _call("get", THREADS_EXCHANGE_URL, params={ "grant_type": "th_exchange_token", "client_secret": THREADS_APP_SECRET, "access_token": short_lived_token,},) or {}
    access_token = exchange_resp.get("access_token")
    seconds = exchange_resp.get("expires_in")
    if not access_token or not seconds:
        logger.error("threads long-lived token exchange failed for user %s", user_id)
        return jsonify({"error": "long-lived token exchange failed"}), 400
    expire_time = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    about = _call("get", THREADS_ME_URL, params={"fields": "id,username", "access_token": access_token},) or {}
    username = about.get("username")
    account_id = about.get("id") or threads_user_id
    if not account_id:
        logger.error("threads profile fetch failed for user %s", user_id)
        return jsonify({"error": "failed to fetch profile"}), 400
    timestamp = datetime.now(timezone.utc).isoformat()
    expire = expire_time.isoformat()
    try:
        store_threads_account(token, user_id, access_token, username, account_id, timestamp, expire)
    except Exception as e:
        logger.error("threads account store failed for user %s: %s", user_id, e)
        return jsonify({"error": "token stored failed to save"}), 500
    logger.info("threads account %s connected for user %s", username, user_id)
    return redirect(homepage or frontend or "/", code=302)

@app.route("/posts-with-metrics", methods=["POST"])
def posts_with_metrics():
    data = request.get_json(silent=True) or {}
    username = data.get("username")
    token = request.cookies.get("token")
    if not username or not token:
        return jsonify({"status": "failed"}), 400
    tokench = au.process(token=token)
    if not tokench["status"]:
        return jsonify({"status": "failed", "reason": tokench["reason"]}), 403
    try:
        rows = dbimp.select_rows( THREADS_TABLE_NAME, select="access_token,token_expire,account_id", filters={"username": username, "id": tokench["user_id"]}, )
    except Exception as e:
        logger.error("db error in posts-with-metrics for %s: %s", username, e)
        return jsonify({"status": "failed"}), 500
    if not rows:
        return jsonify({"status": "failed"}), 400
    row = rows[0]
    access_token = refresh_threads_token(row["token_expire"], row["access_token"], tokench["token"], tokench["user_id"], username)
    account_id = row["account_id"]
    media = get_all_threads_media(access_token, account_id)
    media_ids = [m["id"] for m in media]
    insights = get_threads_insights(access_token, media_ids)
    combined = []
    for m in media:
        mid = m["id"]
        combined.append({ "media_id": mid, "text": m.get("text"), "permalink": m.get("permalink"), "created_at": m.get("timestamp"), "media_url": m.get("media_url"), "metrics": insights.get(mid, {}),})
    return jsonify({"count": len(combined), "posts": combined}), 200

def save_threads_file(typepost):
    files = [f for f in request.files.getlist("file") if f.filename]
    if len(files) != 1:
        return None, None, "exactly one file required (form-data field: file)"
    uploaded_file = files[0]
    uploaded_file.stream.seek(0, os.SEEK_END)
    size = uploaded_file.stream.tell()
    uploaded_file.stream.seek(0)
    head = uploaded_file.stream.read(2048)
    uploaded_file.stream.seek(0)
    mime = magic.from_buffer(head, mime=True)
    if mime not in ALLOWED_MIME_TYPES[typepost]:
        return None, None, f"unsupported file type: {mime}"
    max_size = MAX_VIDEO_SIZE if typepost == "video" else MAX_IMAGE_SIZE
    if size > max_size:
        return None, None, f"file exceeds max size of {max_size} bytes"
    suffix = os.path.splitext(uploaded_file.filename)[1].lower() or (".mp4" if typepost == "video" else ".jpg")
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
        uploaded_file.save(tmp_path)
        if typepost == "video" and not media.process_video(tmp_path, MAX_VIDEO_DURATION):
            cleanup_tmp([tmp_path])
            return None, None, "unable to parse the video"
        if typepost == "image" and not media.process_photo(tmp_path):
            cleanup_tmp([tmp_path])
            return None, None, "unable to parse the photo"
    except Exception:
        cleanup_tmp([tmp_path])
        logger.exception("failed to save the tempfile")
        raise
    return tmp_path, mime, None

def save_carousel_files():
    files = [f for f in request.files.getlist("file") if f.filename]
    if not (2 <= len(files) <= 10):
        return None, "carousel needs between 2 and 10 files (form-data field: file)"
    saved = []
    def fail(message):
        cleanup_tmp([p for p, m, v in saved])
        logger.warning("carousel validation failed: %s", message)
        return None, message
    try:
        for uploaded_file in files:
            uploaded_file.stream.seek(0, os.SEEK_END)
            size = uploaded_file.stream.tell()
            uploaded_file.stream.seek(0)
            head = uploaded_file.stream.read(2048)
            uploaded_file.stream.seek(0)
            mime = magic.from_buffer(head, mime=True)
            is_video = mime in ALLOWED_MIME_TYPES["video"]
            if not is_video and mime not in ALLOWED_MIME_TYPES["image"]:
                return fail(f"unsupported file type: {mime}")
            if size > (MAX_VIDEO_SIZE if is_video else MAX_IMAGE_SIZE):
                return fail(f"{'video' if is_video else 'image'} too large")
            suffix = os.path.splitext(uploaded_file.filename or "")[1].lower() or (".mp4" if is_video else ".jpg")
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                path = tmp.name
            saved.append((path, mime, is_video))
            uploaded_file.save(path)
            if is_video and not media.process_video(path, MAX_VIDEO_DURATION):
                return fail("unable to parse a video")
            if not is_video and not media.process_photo(path):
                return fail("unable to parse a photo")
        return saved, None
    except Exception:
        cleanup_tmp([p for p, m, v in saved])
        logger.exception("carousel validation crashed")
        raise

def post_media_job(random_uuid, typepost, names, skipped, access_tokens, threads_user_ids, text, publish_now, timee, comment, message, user_id, tmp_path, mime):
    try:
        media_url = None
        if tmp_path:
            service = dpp.get_drive_service(user_id)
            created_file, err = dpp.upload_path_to_drive(service, tmp_path, os.path.basename(tmp_path), mime)
            media_url = created_file.get("webContentLink") if created_file else None
            if err or not media_url:
                logger.error("drive upload failed for user %s: %s", user_id, err)
                job_failed(random_uuid, f"drive upload failed: {err or 'no download link returned'}")
                return
        uploaded, failedd = process_threads_text_posts(names, access_tokens, threads_user_ids, publish_now, timee, text, comment, message, user_id, typepost, media_url if typepost == "image" else None, media_url if typepost == "video" else None)
        logger.info("%s post done for %s, uploaded=%s", typepost, user_id, uploaded)
        _finish(random_uuid, uploaded, skipped + failedd, publish_now)
    except Exception as e:
        logger.exception("unable to post the %s for %s", typepost, user_id)
        job_failed(random_uuid, f"job crashed: {e}")
    finally:
        cleanup_tmp([tmp_path])

def _start_post(typepost, data):
    tokench = au.process(token=request.cookies.get("token"))
    if not tokench["status"]:
        return jsonify({"status": "failed", "reason": tokench["reason"]}), 403
    publish_now = str(data.get("publish")).strip().lower() == "true"
    timee, err = _resolve_time(publish_now, data.get("time"))
    if err:
        return err
    if typepost == "text" and not (data.get("text") or "").strip():
        return jsonify({"error": "text is required"}), 400
    random_uuid = new_job_id()
    tmp_path = None
    mime = None
    if typepost in ("image", "video"):
        try:
            tmp_path, mime, error = save_threads_file(typepost)
        except Exception:
            job_failed(random_uuid, "failed to process the uploaded file")
            return jsonify({"success": False, "job_id": random_uuid, "error": "failed to process the uploaded file"}), 500
        if error:
            job_failed(random_uuid, error)
            return jsonify({"success": False, "job_id": random_uuid, "error": error}), 400
    access_tokens, threads_user_ids, text, err, names, skipped = _authenticate(data, tokench)
    if err:
        cleanup_tmp([tmp_path])
        return err
    set_processing(random_uuid)
    try:
        executor.submit(post_media_job, random_uuid, typepost, names, skipped, access_tokens, threads_user_ids, text, publish_now, timee, data.get("comment"), data.get("message"), tokench["user_id"], tmp_path, mime)
    except Exception:
        logger.exception("failed to queue the %s post for user %s", typepost, tokench["user_id"])
        cleanup_tmp([tmp_path])
        job_failed(random_uuid, "could not queue the job")
        return jsonify({"success": False, "job_id": random_uuid, "error": "could not queue the job, try again"}), 503
    return jsonify({"success": True, "job_id": random_uuid}), 200

@app.route("/post/text", methods=["POST"])
def post_threads_text():
    data = request.get_json(silent=True) or {}
    return _start_post("text", data)

@app.route("/post/image", methods=["POST"])
def post_threads_image():
    return _start_post("image", request.form)

@app.route("/post/video", methods=["POST"])
def post_threads_video():
    return _start_post("video", request.form)

def post_carousel(random_uuid, names, skipped, access_tokens, threads_user_ids, text, publish_now, timee, comment, message, user_id, saved):
    uploaded_files = []
    try:
        service = dpp.get_drive_service(user_id)
        media_urls = []
        items = []
        for path, mime, is_video in saved:
            created_file, err = dpp.upload_path_to_drive(service, path, os.path.basename(path), mime)
            media_url = created_file.get("webContentLink") if created_file else None
            file_id = created_file.get("id") if created_file else None
            if err or not media_url or not file_id:
                logger.error("drive upload failed for user %s: %s", user_id, err)
                for uploaded_id in uploaded_files:
                    dpp.deleteFile(service, uploaded_id)
                job_failed(random_uuid, f"drive upload failed: {err or 'no download link returned'}")
                return
            uploaded_files.append(file_id)
            media_urls.append(media_url)
            items.append({"type": "VIDEO" if is_video else "IMAGE", "url": media_url})
        cleanup_tmp([p for p, m, v in saved])
        now = datetime.now(timezone.utc)
        later = (not publish_now) and now + timedelta(hours=24) < timee < now + timedelta(hours=72)
        if later:
            combi = json.dumps({"comment": comment, "message": message})
            try:
                sccc.insert_post(user_id=json.dumps(threads_user_ids),scheduled_time=timee,access_token="",typeee="carousal_later1",text1=combi,text2=user_id,text3=text,media_id=json.dumps(media_urls),)
            except Exception as e:
                logger.exception("unable to schedule the carousel for %s", user_id)
                delete_drive_urls(user_id, media_urls)
                job_failed(random_uuid, f"unable to schedule: {e}")
                return
            logger.info("carousel job added for %s accounts of user %s", len(threads_user_ids), user_id)
            job_done(random_uuid, names, skipped, state="scheduled")
            return
        uploaded, failedd = process_threads_carousel(names, access_tokens, threads_user_ids, items, text, publish_now, timee, comment, message, user_id)
        logger.info("carousel done for %s, uploaded=%s", user_id, uploaded)
        delete_drive_urls(user_id, media_urls)
        _finish(random_uuid, uploaded, skipped + failedd, publish_now)
    except Exception as e:
        logger.exception("carousel post failed for %s", user_id)
        job_failed(random_uuid, f"job crashed: {e}")
    finally:
        cleanup_tmp([p for p, m, v in saved])

@app.route("/post/carousel", methods=["POST"])
def post_threads_carousel():
    data = request.form
    tokench = au.process(token=request.cookies.get("token"))
    if not tokench["status"]:
        return jsonify({"status": "failed", "reason": tokench["reason"]}), 403
    publish_now = str(data.get("publish")).strip().lower() == "true"
    timee, terr = _resolve_time(publish_now, data.get("time"))
    if terr:
        return terr
    random_uuid = new_job_id()
    try:
        saved, error = save_carousel_files()
    except Exception:
        job_failed(random_uuid, "failed to process the uploaded files")
        return jsonify({"success": False, "job_id": random_uuid, "error": "failed to process the uploaded files"}), 500
    if error:
        job_failed(random_uuid, error)
        return jsonify({"success": False, "job_id": random_uuid, "error": error}), 400
    access_tokens, threads_user_ids, text, err, names, skipped = _authenticate(data, tokench)
    if err:
        cleanup_tmp([p for p, m, v in saved])
        return err
    set_processing(random_uuid)
    try:
        executor.submit(post_carousel, random_uuid, names, skipped, access_tokens, threads_user_ids, text, publish_now, timee, data.get("comment"), data.get("message"), tokench["user_id"], saved)
    except Exception:
        logger.exception("failed to queue the carousel for user %s", tokench["user_id"])
        cleanup_tmp([p for p, m, v in saved])
        job_failed(random_uuid, "could not queue the job")
        return jsonify({"success": False, "job_id": random_uuid, "error": "could not queue the job, try again"}), 503
    return jsonify({"success": "added", "job_id": random_uuid}), 200

@app.route("/post/status/<job_id>", methods=["GET"])
@limiter.limit("60 per minute")
def post_status(job_id):
    data = dbimp.cache.get(job_id)
    if data is None:
        return jsonify({"status": False, "state": "unknown", "error": "job not found or expired"}), 404
    return jsonify(data), 200

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=5000)