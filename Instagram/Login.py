import uuid
import media_proces as media
import magic
import tempfile
import os
import Instagram.schedule_video as sccc
import database.UserDB as dbimp
import requests
from urllib.parse import urlencode
from flask_cors import CORS
from flask import Flask, request, jsonify , redirect
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import limit as lmmm
import Drive.dep as dpp
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import authnew as au
from moviepy import VideoFileClip
import Instagram.upload as uploadd
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
load_dotenv()
import logging
executor = ThreadPoolExecutor(max_workers=2)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("instagram_api")
app = Flask(__name__)
frontend = os.environ.get("front_end")
homepage = os.environ.get("homepage")
if not frontend:
    raise RuntimeError("front_end env var is not set")
CORS(app, origins=[frontend], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
limiter = Limiter(get_remote_address, app=app, default_limits=["20 per minute"])
serializer = URLSafeTimedSerializer(app.secret_key)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024
IG_APP_ID = os.getenv("IG_APP_ID")
IG_APP_SECRET = os.getenv("IG_APP_SECRET")
IG_REDIRECT_URI = os.getenv("IG_REDIRECT_URI")
INSTAGRAM_AUTH_URL = "https://www.instagram.com/oauth/authorize"
STATE_MAX_AGE = 600
TABLE_NAME = "instagram"
SCOPE = "instagram_business_basic,instagram_business_content_publish,instagram_business_manage_comments"
MAX_SIZE = 290 * 1024 * 1024
VIDEO_EXTENSIONS = (".mp4", ".mov", ".avi", ".mkv", ".webm")
IMAGE_EXTENSIONS = (".jpg", ".png", ".jpeg")
ALLOWED_MIME_TYPES = {"image": { "image/jpeg", }, "video": { "video/mp4", }, "story": { "image/jpeg","video/mp4", }, "carousel": { "image/jpeg","video/mp4", }, "photo": { "image/jpeg", }, "reel": { "video/mp4", },}
MAX_REEL_SECONDS = 15 * 60
MIN_REEL_SECONDS = 3
MAX_STORY_SECONDS = 59
MIN_STORY_SECONDS = 3
PHOTO_SIZE = 10 * 1024 * 1024
STORY_SIZE = 100 * 1024 * 1024
REEL_SIZE = 100 * 1024 * 1024
MEDIA_DIR = "/media"
FFMPEG_THREADS = 2
NICE_LEVEL = "10"
MAX_FAILURES = 3
RESULT_TTL = 3600
session = requests.Session()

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

def get_duration(file_path):
    ext = os.path.splitext(file_path)[1].lower()
    if ext in IMAGE_EXTENSIONS:
        return 1
    with VideoFileClip(file_path) as video:
        return video.duration

def is_video_file(filename):
    return filename.lower().endswith(VIDEO_EXTENSIONS)

def cleanup_tmp(paths):
    for path in paths or []:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            logger.warning(f"could not remove temp file {path}")

def job_failed(random_uuid, error):
    dbimp.cache.set(random_uuid, {"status": False, "state": "failed", "error": str(error)}, ex=RESULT_TTL)

def job_done(random_uuid, uploaded, failed):
    dbimp.cache.set(random_uuid, {"status": True, "state": "published", "uploaded": uploaded, "failed": failed}, ex=RESULT_TTL)

def get_files_and_validate(request, media_type):
    def err(message):
        return None, None, None, None, message
    uploaded_files = [f for f in request.files.getlist("file") if f.filename]
    if not uploaded_files:
        return err("at least one file required (form-data field: file)")
    if media_type in ("reel", "photo", "story") and len(uploaded_files) > 1:
        return err(f"{media_type} allows only 1 file")
    if media_type == "carousel" and not (2 <= len(uploaded_files) <= 10):
        return err("carousel requires 2 to 10 files")
    tmp_files, durations, sizes, is_video = [], [], [], []
    total_size = 0
    def fail(message):
        logger.warning(f"{media_type} validation failed: {message}")
        cleanup_tmp([f["path"] for f in tmp_files])
        return err(message)
    try:
        for uf in uploaded_files:
            uf.stream.seek(0, os.SEEK_END)
            size = uf.stream.tell()
            uf.stream.seek(0)
            head = uf.stream.read(2048)
            uf.stream.seek(0)
            mime = magic.from_buffer(head, mime=True)
            if mime not in ALLOWED_MIME_TYPES[media_type]:
                return fail(f"unsupported file type: {mime}")
            video = mime.startswith("video/")
            total_size += size
            if total_size > MAX_SIZE:
                return fail("total upload size exceeds limit")
            suffix = os.path.splitext(uf.filename)[1].lower()
            if suffix not in IMAGE_EXTENSIONS and suffix not in VIDEO_EXTENSIONS:
                return fail("invalid extension")
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp_path = tmp.name
            tmp_files.append({"path": tmp_path, "filename": uf.filename, "mimetype": mime})
            uf.save(tmp_path)
            duration = None
            if video:
                try:
                    duration = get_duration(tmp_path)
                except Exception:
                    logger.exception("get_duration failed")
                    return fail("could not read video duration")
            if media_type == "reel":
                if not video :
                    return fail("reel must be a video")
                if size > REEL_SIZE or not (MIN_REEL_SECONDS <= duration <= MAX_REEL_SECONDS) or not media.process_video(tmp_path , MAX_REEL_SECONDS):
                    return fail("reel failed size/duration validation")
            elif media_type == "story":
                if video:
                    if size > STORY_SIZE or not (MIN_STORY_SECONDS <= duration <= MAX_STORY_SECONDS) or not media.process_video(tmp_path , MAX_STORY_SECONDS):
                        return fail("story failed size/duration validation")
                elif size > PHOTO_SIZE:
                    return fail("story photo exceeds max size")
            elif media_type == "photo":
                if size > PHOTO_SIZE or not media.process_photo(tmp_path):
                    return fail("photo failed size validation")
            elif media_type == "carousel":
                limit = REEL_SIZE if video else PHOTO_SIZE
                if size > limit :
                    return fail("carousel item exceeds max size")
                if not video and not media.process_photo(tmp_path):
                    return fail("unable to parse photo")
                if video and (duration > MAX_STORY_SECONDS or not media.process_video(tmp_path , MAX_STORY_SECONDS)):
                    return fail("carousel video exceeds max duration")
            sizes.append(size)
            durations.append(duration)
            is_video.append(video)
        logger.info(f"{media_type} validated: {len(tmp_files)} file(s), {total_size} bytes")
        return tmp_files, is_video, durations, sizes, None
    except Exception:
        cleanup_tmp([f["path"] for f in tmp_files])
        logger.exception(f"{media_type} validation crashed")
        raise

def upload_files_to_drive(service, tmp_files):
    results = []
    uploaded_drive_ids = []
    for f in tmp_files:
        created_file , err = dpp.upload_path_to_drive(service=service,file_path=f["path"],filename=f["filename"],mimetype=f["mimetype"])
        if err :
            logger.error(f"unable to add the file to drive {f['filename']}: {err}")
            for uploaded_drive_id in uploaded_drive_ids :
                dpp.deleteFile(service=service,file_id=uploaded_drive_id)
            return None , None , err
        results.append({ "file_id": created_file.get("id"), "webViewLink": created_file.get("webViewLink"), "webContentLink": created_file.get("webContentLink"), "status": "uploaded", })
        uploaded_drive_ids.append(created_file.get("id"))
        logger.info(f"uploaded {f['filename']} to drive as {created_file.get('id')}")
    return results, uploaded_drive_ids, None

def get_authenticated_access_token(user_id, token, account_id):
    rows = dbimp.select_rows(TABLE_NAME,select="access_token,token_expire",filters={"account_id": account_id, "id": user_id})
    if not rows:
        return None, (jsonify({"error": "no instagram account linked"}),404)
    row = rows[0]
    access_token = row["access_token"]
    raw_expiry = row["token_expire"]
    if not access_token or not raw_expiry:
        return None, (jsonify({"error": "missing access_token"}),400)
    if isinstance(raw_expiry, str):
        token_expiry = datetime.fromisoformat(raw_expiry)
    else:
        token_expiry = raw_expiry
    if token_expiry.tzinfo is None:
        token_expiry = token_expiry.replace(tzinfo=timezone.utc)
    if token_expiry - datetime.now(timezone.utc) < timedelta(days=2):
        logger.info(f"refreshing instagram token for account {account_id}")
        access_token = uploadd.refresh_token11(token, user_id, access_token)
    return access_token, None

def _is_true(value):
    return str(value).strip().lower() == "true"

def _resolve_post_time(body):
    now = datetime.now(timezone.utc)
    if _is_true(body.get("publish")):
        return True, now, now, None
    post_time = parse_datetime(body.get("time") or "")
    if post_time is None:
        return False, now, None, "invalid or missing date/time"
    if post_time.tzinfo is None:
        post_time = post_time.replace(tzinfo=timezone.utc)
    if not (now + timedelta(minutes=5) <= post_time <= now + timedelta(days=4)):
        return False, now, None, "invalid time for posting"
    return False, now, post_time, None

def _load_rows(tokench):
    rows = dbimp.select_rows(TABLE_NAME,select="username,account_id",filters={"id": tokench["user_id"]},)
    return {r["username"]: r for r in rows}

def _run_jobs(typeofpost, usernames, rows_by_username, tokench, post_fn, token, tmp_files, is_video, duration, size, random_uuid):
    service = None
    drive_ids = []
    try:
        if not lmmm.checkk(tokench["token"], tokench["user_id"], datetime.now(timezone.utc).isoformat(), len(usernames)):
            cleanup_tmp([f["path"] for f in tmp_files])
            job_failed(random_uuid, "posting limit reached")
            return
        logger.info(f"{typeofpost} job started for {len(usernames)} account(s)")
        try:
            service = dpp.authenticate_and_get_service(token)
            items, drive_ids, upload_err = upload_files_to_drive(service, tmp_files)
        finally:
            cleanup_tmp([f["path"] for f in tmp_files])
        if upload_err:
            logger.error(f"{typeofpost} job aborted: {upload_err}")
            job_failed(random_uuid, f"drive upload failed: {upload_err}")
            return
        media_urls = [i["webContentLink"] for i in items]
        failures = 0
        userss = []
        failedd = []
        for index, user in enumerate(usernames):
            if failures >= MAX_FAILURES:
                logger.warning(f"aborting {typeofpost} job after {MAX_FAILURES} failures")
                for skipped in usernames[index:]:
                    failedd.append({"account": skipped, "reason": "skipped after too many failures"})
                break
            row = rows_by_username.get(user)
            if row is None:
                failures += 1
                logger.warning(f"no account row for {user}")
                failedd.append({"account": user, "reason": "account not linked"})
                continue
            access_token, err = get_authenticated_access_token(tokench["user_id"], tokench["token"], user)
            if err:
                failures += 1
                logger.warning(f"access token error for {user}: {err}")
                failedd.append({"account": user, "reason": "access token error"})
                continue
            try:
                sucesss = post_fn(access_token, row["account_id"], media_urls,is_video,size,duration)
                if sucesss :
                    userss.append(user)
                    logger.info(f"{typeofpost} posted for {user}")
                else:
                    failures += 1
                    failedd.append({"account": user, "reason": "instagram rejected the post"})
            except Exception as e:
                failures += 1
                logger.exception(f"unable to post {typeofpost} for {user}")
                failedd.append({"account": user, "reason": str(e) or "unexpected error"})
        logger.info(f"{typeofpost} job finished: {len(userss)} ok, {len(failedd)} failed")
        if not userss:
            for drive_id in drive_ids:
                dpp.deleteFile(service, drive_id)
            job_failed(random_uuid, "posting failed for every account: " + "; ".join(f"{f['account']} ({f['reason']})" for f in failedd))
            return
        job_done(random_uuid, userss, failedd)
    except Exception as e:
        logger.exception(f"{typeofpost} job crashed")
        cleanup_tmp([f["path"] for f in tmp_files])
        if service and drive_ids:
            for drive_id in drive_ids:
                try:
                    dpp.deleteFile(service, drive_id)
                except Exception:
                    logger.exception("could not delete drive file after crash")
        job_failed(random_uuid, f"job crashed: {e}")

def _start_job(typeofpost, usernames, rows_by_username, tokench, post_fn, token):
    random_uuid = str(uuid.uuid4())
    try:
        tmp_files, is_video, duration, size, error = get_files_and_validate(request, typeofpost)
    except Exception:
        job_failed(random_uuid, "failed to process the uploaded file(s)")
        return jsonify({"success": False, "job_id": random_uuid, "error": "failed to process the uploaded file(s)"}), 500
    if error:
        job_failed(random_uuid, error)
        return jsonify({"success": False, "job_id": random_uuid, "error": error}), 400
    dbimp.cache.set(random_uuid, {"status": None, "state": "processing"},ex=300)
    try:
        executor.submit(_run_jobs, typeofpost, usernames, rows_by_username, tokench, post_fn, token, tmp_files, is_video, duration, size, random_uuid )
    except Exception:
        logger.exception(f"failed to queue the upload for {typeofpost} for {usernames} from the user {tokench['user_id']}")
        cleanup_tmp([f["path"] for f in tmp_files])
        job_failed(random_uuid, "failed to queue the upload")
        return jsonify({"success": False, "job_id": random_uuid, "error": "failed to queue the upload"}), 500
    return jsonify({"success": "added", "job_id": random_uuid}), 200

@app.route("/auth/login", methods=["POST"])
@limiter.limit("10 per minute")
def instagram_login():
    body = request.get_json(silent=True) or {}
    token = body.get("token")
    tokench = au.process(token=token)
    if not tokench["status"]:
        return jsonify({"status": "failed", "reason": tokench["reason"]}), 403
    user_id = tokench["user_id"]
    state = serializer.dumps(user_id)
    params = {"client_id": IG_APP_ID,"redirect_uri": IG_REDIRECT_URI,"scope": SCOPE,"response_type": "code","state": state,}
    auth_url = INSTAGRAM_AUTH_URL + "?" + urlencode(params)
    logger.info(f"instagram login url issued for user {user_id}")
    return jsonify({"auth_url": auth_url}) , 200

def store_instagram_account(token, user_id, access_token, username, account_id, timestamp, expire):
    dbimp.insert_rows( TABLE_NAME,{"access_token": access_token, "timestamp": timestamp, "token_expire": expire,"username": username, "account_id": account_id,"id": user_id},)
    dbimp.update_rows( "users", {"instagram": True}, {"user_id": user_id})

def clean(value):
    return (value or "").split("#", 1)[0].strip()

@app.route("/auth/callback", methods=["GET"])
def instagram_callback():
    code = clean(request.args.get("code"))
    state = clean(request.args.get("state"))
    if not code or not state:
        return jsonify({"error": "missing code or state"}), 400
    try:
        user_id = serializer.loads(state, max_age=STATE_MAX_AGE)
    except SignatureExpired:
        logger.warning("instagram callback state expired")
        return jsonify({"error": "state expired, please reconnect"}), 400
    except BadSignature as e:
        logger.warning("instagram callback invalid state")
        return jsonify({"error": "invalid state"}), 400
    try:
        token_resp = session.post("https://api.instagram.com/oauth/access_token",data={"client_id": IG_APP_ID, "client_secret": IG_APP_SECRET,"grant_type": "authorization_code","redirect_uri": IG_REDIRECT_URI, "code": code},timeout=10,).json()
        short_token = token_resp.get("access_token")
        if not short_token:
            logger.error("instagram token exchange failed")
            return jsonify({"error": "token exchange failed", "details": token_resp}), 400
        long_resp = session.get("https://graph.instagram.com/access_token",params={"grant_type": "ig_exchange_token", "client_secret": IG_APP_SECRET,"access_token": short_token},timeout=10,).json()
        long_token = long_resp.get("access_token")
        seconds = long_resp.get("expires_in")
        if not long_token or not seconds:
            logger.error("instagram long token exchange failed")
            return jsonify({"error": "long token exchange failed", "details": long_resp}), 400
        about = session.get("https://graph.instagram.com/me",params={"fields": "id,username,account_type,media_count", "access_token": long_token},timeout=10,).json()
    except requests.RequestException as e:
        logger.exception("instagram request failed")
        return jsonify({"error": "instagram request failed", "details": str(e)}), 502
    now = datetime.now(timezone.utc)
    db_token = au.jsonspoof(user_id=user_id, timestamp=now + timedelta(hours=1))
    try:
        store_instagram_account(db_token, user_id, long_token, about.get("username"), about.get("id"),now.isoformat(), (now + timedelta(seconds=seconds)).isoformat(),)
    except Exception as e:
        logger.exception("failed to save instagram token")
        return jsonify({"error": "failed to save token", "details": str(e)}), 500
    logger.info(f"instagram account {about.get('username')} connected for user {user_id}")
    return redirect(homepage, code=302)

@app.route("/posts/", methods=["POST"])
@limiter.limit("10 per minute")
def get_instagram_posts():
    body = request.get_json(silent=True) or {}
    account_id = body.get("account_id")
    token = body.get("token")
    tokench = au.process(token=token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    access_token, err = get_authenticated_access_token(tokench["user_id"], tokench["token"], account_id)
    if err:
        return err
    fields = "id,caption,media_type,media_url,thumbnail_url,permalink,timestamp,like_count,comments_count"
    url = "https://graph.instagram.com/me/media"
    params = {"fields": fields, "access_token": access_token}
    posts = []
    while url:
        resp = session.get(url, params=params, timeout=15).json()
        if "error" in resp:
            logger.error(f"posts fetch error for {account_id}: {resp['error']}")
            return jsonify(resp), 400
        posts.extend(resp.get("data", []))
        url = resp.get("paging", {}).get("next")
        params = None
    post_ids = [p["id"] for p in posts]
    workflows = sccc.get_workflows(post_ids)
    for p in posts:
        wf = workflows.get(p["id"])
        p["workflow"] = {"comment": wf[1], "message": wf[2]} if wf else None
    logger.info(f"fetched {len(posts)} posts for {account_id}")
    return jsonify({"count": len(posts), "post_ids": post_ids, "posts": posts}), 200

@app.route("/upload/story", methods=["POST"])
@limiter.limit("3 per minute")
def story():
    body = request.form
    usernames = body.getlist("account_id")
    token = body.get("token")
    if not usernames:
        return jsonify({"error": "at least one username is required"}), 400
    if not token:
        return jsonify({"error": "token are required"}), 400
    tokench = au.process(token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    publish_now, now, post_time, err = _resolve_post_time(body)
    if err:
        return jsonify({"error": err}), 400
    rows_by_username = _load_rows(tokench)
    def post_fn(access_token, ig_user_id, media_urls,is_video,size,duration):
        id_post = uploadd.post_story(access_token=access_token,ig_user_id=ig_user_id,media_size=size[0],media_url=media_urls[0],publish=publish_now,is_video=is_video,media_duration=duration,timmmm=post_time,user_id=tokench["user_id"])
        if not id_post :
            return False
        return True
    return _start_job("story", usernames, rows_by_username, tokench, post_fn, token)

@app.route("/upload/photo", methods=["POST"])
@limiter.limit("3 per minute")
def photo():
    body = request.form
    usernames = body.getlist("account_id")
    token = body.get("token")
    caption = body.get("caption", "")
    comment = body.get("comment") or ""
    message = body.get("message") or ""
    if not usernames:
        return jsonify({"error": "at least one username is required"}), 400
    if not token:
        return jsonify({"error": "token is required"}), 400
    tokench = au.process(token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    publish_now, now, post_time, err = _resolve_post_time(body)
    if err:
        return jsonify({"error": err}), 400
    rows_by_username = _load_rows(tokench)
    def post_fn(access_token, ig_user_id, media_urls,is_video,size,duration):
        id_post = uploadd.post_photo(access_token=access_token,ig_user_id=ig_user_id,image_url=media_urls[0],caption=caption,media_size=size[0],publish=publish_now,timmmm=post_time,message=message,comment=comment,user_id=tokench["user_id"])
        if not id_post :
            return False
        if publish_now and comment and message:
            if not sccc.inert_workflow(id_post, message, comment) :
                return False
        return True
    return _start_job("photo", usernames, rows_by_username, tokench, post_fn, token)

@app.route("/upload/reel", methods=["POST"])
@limiter.limit("3 per minute")
def video():
    body = request.form
    usernames = body.getlist("account_id")
    token = body.get("token")
    caption = body.get("caption", "")
    comment = body.get("comment") or ""
    message = body.get("message") or ""
    if not usernames:
        return jsonify({"error": "at least one username is required"}), 400
    if not token:
        return jsonify({"error": "token is required"}), 400
    tokench = au.process(token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    publish_now, now, post_time, err = _resolve_post_time(body)
    if err:
        return jsonify({"error": err}), 400
    rows_by_username = _load_rows(tokench)
    def post_fn(access_token, ig_user_id, media_urls,is_video,size,duration):
        id_post = uploadd.post_video(access_token=access_token,ig_user_id=ig_user_id,video_url=media_urls[0],media_size=size[0],caption=caption,publish=publish_now,as_reel=True,media_duration=duration,timmmm=post_time,message=message,comment=comment,user_id=tokench["user_id"])
        if not id_post :
            return False
        if publish_now and comment and message:
            if not sccc.inert_workflow(id_post, message, comment):
                return False
        return True
    return _start_job("reel", usernames, rows_by_username, tokench, post_fn, token)

@app.route("/upload/carousel", methods=["POST"])
@limiter.limit("3 per minute")
def carousel():
    body = request.form
    usernames = body.getlist("account_id")
    token = body.get("token")
    caption = body.get("caption", "")
    comment = body.get("comment") or ""
    message = body.get("message") or ""
    if not usernames:
        return jsonify({"error": "at least one username is required"}), 400
    if not token:
        return jsonify({"error": "token is required"}), 400
    tokench = au.process(token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    publish_now, now, post_time, err = _resolve_post_time(body)
    if err:
        return jsonify({"error": err}), 400
    rows_by_username = _load_rows(tokench)
    def post_fn(access_token, ig_user_id, media_urls,is_video,size,duration):
        id_post = uploadd.post_carousel(access_token=access_token,ig_user_id=ig_user_id,is_video=is_video,media_size=size,media_duration=duration,media_urls=media_urls,publish=publish_now,caption=caption,timmmm=post_time,message=message,comment=comment,user_id=tokench["user_id"])
        if not id_post :
            return False
        if publish_now and comment and message:
            if not sccc.inert_workflow(id_post, message, comment):
                return False
        return True
    return _start_job("carousel", usernames, rows_by_username, tokench, post_fn, token)

@app.route("/upload/status/<job_id>", methods=["GET"])
@limiter.limit("60 per minute")
def upload_status(job_id):
    data = dbimp.cache.get(job_id)
    if data is None:
        return jsonify({"status": False, "state": "unknown", "error": "job not found or expired"}), 404
    return jsonify(data), 200

@app.route("/insight", methods=["POST"])
@limiter.limit("10 per minute")
def insight():
    body = request.get_json(silent=True) or {}
    is_story = body.get("is_story")
    media_id = body.get("media_id")
    account_id = body.get("account_id")
    token = body.get("token")
    tokench = au.process(token=token)
    if not tokench["status"]:
        return jsonify({"success": False, "message": "token_invalid"}), 400
    access_token, err = get_authenticated_access_token(tokench["user_id"],tokench["token"],account_id)
    if err: return err
    is_story = str(is_story).strip().lower() == "true" if is_story else False
    try:
        result = uploadd.get_media_insights(access_token=access_token, media_id=media_id , story = is_story)
    except Exception as e:
        logger.exception(f"unable to fetch insight for media {media_id}")
        return jsonify({"success": False, "message": f"Unable to fetch insight: {e}"}), 500
    if result["success"]:
        return jsonify({"success": True, "data": result["data"]}), 200
    else:
        logger.error(f"insight error for media {media_id}: {result['error']}")
        return jsonify({"success": False, "message": result["error"]}), 500

if __name__ == "__main__":
    app.run(port=5000, debug=True)