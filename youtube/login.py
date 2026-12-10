import uuid
import media_proces as media
import os
import limit as lmmm
import json
import tempfile
import time
from datetime import datetime, timezone, timedelta
import magic
import requests
import Instagram.schedule_video as sccc
from flask import Flask, request, jsonify , redirect
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
import google.auth.transport.requests
import isodate
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from google_auth_oauthlib.flow import Flow
import database.UserDB as dbimp
import authnew as au
import Drive.dep as dpp
from concurrent.futures import ThreadPoolExecutor
import logging
from dotenv import load_dotenv
load_dotenv()
YOUTUBE_SCOPES = [ "https://www.googleapis.com/auth/youtube.upload","https://www.googleapis.com/auth/youtube.readonly","https://www.googleapis.com/auth/drive.readonly","https://www.googleapis.com/auth/yt-analytics.readonly",]
CLIENT_SECRETS_FILE = "client_secret.json"
BASE_URL = os.environ.get("BASE_URL")
STATE_MAX_AGE = 600  
MAX_VIDEO_SIZE = 50 * 1024 * 1024  
RESUMABLE_UPLOAD_MAX_RETRIES = 3
ALLOWED_MIME_TYPES = { "video/mp4", "video/quicktime", "video/webm", "video/x-msvideo", "video/x-ms-wmv", "video/mpeg", "video/3gpp", "video/x-flv", "video/ogg"}
MAX_SHORT_SECONDS = 180
MAX_FAILURE = 3
RETRIABLE_STATUS_CODES = (500, 502, 503, 504)
MAX_UPLOAD_WORKERS = 4
MEDIA_DIR = "/media"
FFMPEG_THREADS = 2
NICE_LEVEL = "10"
CACHE_TTL = 300
YOUTUBE_API_KEY = os.getenv("Youtube_api_key")
YOUTUBE_DATA_URL = "https://www.googleapis.com/youtube/v3"
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("drive_api")
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 52 * 1024 * 1024   
executor = ThreadPoolExecutor(max_workers=MAX_UPLOAD_WORKERS)
app.secret_key = os.environ.get("FLASK_SECRET_KEY")
Clientid = os.environ.get("client_id")
Clientsec = os.environ.get("client_secrect")
frontend = os.environ.get("front_end")
homepage = os.environ.get("homepage")
if not frontend:
    raise RuntimeError("front_end env var is not set")
CORS(app, origins=[frontend], supports_credentials=True, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], allow_headers=["Content-Type", "Authorization", "Request-ID"])
TABLE_NAME = "youtube"
limiter = Limiter(get_remote_address, app=app, default_limits=["60 per minute"])
serializer = URLSafeTimedSerializer(app.secret_key)
session = requests.Session()    

def _err(message, code, **extra):
    return jsonify({"status": False, "error": message, **extra}), code

def _to_aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

def _expiry_to_iso(dt: datetime | None) -> str | None:
    if not dt:
        return None
    return _to_aware_utc(dt).isoformat()

def _iso_to_aware_utc(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    return _to_aware_utc(datetime.fromisoformat(iso_str))

def _set_job_state(job_id, payload):
    try:
        dbimp.cache.set(job_id, json.dumps(payload), ex=CACHE_TTL)
    except Exception:
        logger.exception(f"unable to set the job state for {job_id}")

def build_flow():
    return Flow.from_client_config({"web": { "client_id": Clientid, "client_secret": Clientsec, "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": "https://oauth2.googleapis.com/token",   "redirect_uris": [f"{BASE_URL}/youtube/auth/callback"],}}, scopes=YOUTUBE_SCOPES, redirect_uri=f"{BASE_URL}/youtube/auth/callback",autogenerate_code_verifier=True)

def save_youtube_account_web( user_id, channel_id, channel_title, creds: Credentials):
    payload = { "id": user_id, "account_id": channel_id, "channel_title": channel_title, "access_token": creds.token, "refresh_token": creds.refresh_token, "token_expire": _expiry_to_iso(creds.expiry), "timestamp": datetime.now(timezone.utc).isoformat(), }
    dbimp.update_rows("users",{"youtube":True},{"user_id":user_id})
    rows = dbimp.select_rows( TABLE_NAME, select="account_id", filters={"id": user_id, "account_id": channel_id},    )
    if rows:
        dbimp.update_rows(TABLE_NAME, payload, filters={"id": user_id, "account_id": channel_id})
    else:
        dbimp.insert_rows( TABLE_NAME, payload)

def get_youtube_credentials_for_account(token, user_id, channel_id):
    rows = dbimp.select_rows( TABLE_NAME, select="access_token,refresh_token,token_expire",filters={"id": user_id, "account_id": channel_id},)
    row = rows[0] if rows else None
    if not row:
        return None
    creds = Credentials( token=row["access_token"], refresh_token=row["refresh_token"], token_uri="https://oauth2.googleapis.com/token", client_id=Clientid, client_secret=Clientsec,scopes=YOUTUBE_SCOPES,    )
    expiry = _iso_to_aware_utc(row.get("token_expire"))
    needs_refresh = expiry is None or (expiry - datetime.now(timezone.utc) < timedelta(minutes=5))
    if needs_refresh and creds.refresh_token:
        creds.refresh(google.auth.transport.requests.Request())
        dbimp.update_rows( TABLE_NAME, {"access_token": creds.token, "token_expire": _expiry_to_iso(creds.expiry)},filters={"id": user_id, "account_id": channel_id},        )
    return creds

def get_youtube_credentials_for_account_web(channel_id):
    rows = dbimp.select_rows( TABLE_NAME, select="access_token,refresh_token,token_expire", filters={"account_id": channel_id}, )
    row = rows[0] if rows else None
    if not row:
        return None
    creds = Credentials( token=row["access_token"], refresh_token=row["refresh_token"], token_uri="https://oauth2.googleapis.com/token", client_id=Clientid, client_secret=Clientsec, scopes=YOUTUBE_SCOPES,)
    expiry = _iso_to_aware_utc(row.get("token_expire"))
    needs_refresh = expiry is None or (expiry - datetime.now(timezone.utc) < timedelta(minutes=5))
    if needs_refresh and creds.refresh_token:
        creds.refresh(google.auth.transport.requests.Request())
        dbimp.update_rows( TABLE_NAME, {"access_token": creds.token, "token_expire": _expiry_to_iso(creds.expiry)}, filters={"account_id": channel_id},)
    return creds

def shorts_query(user_id, access_token, media_id, typee):
    for i in range(7):
        timesss = (datetime.now(timezone.utc) + timedelta(days=i)).isoformat()
        sccc.insert__story1(user_id, timesss, access_token, media_id, typee) 

def get_valid_access_token11(channel_id,client_id, client_secret, refresh_token, access_token,expires_at_iso):
    now = datetime.now(timezone.utc)
    expiry = _iso_to_aware_utc(expires_at_iso)
    if access_token and expiry and now < expiry - timedelta(seconds=60):
        return access_token
    resp = session.post( "https://oauth2.googleapis.com/token", data={ "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh_token, "grant_type": "refresh_token", }, timeout=10,     )
    resp.raise_for_status()
    token_data = resp.json()
    new_access_token = token_data["access_token"]
    new_expiry_iso = (now + timedelta(seconds=token_data.get("expires_in", 3600))).isoformat()
    try:
        dbimp.update_rows(TABLE_NAME, {"access_token": new_access_token, "token_expire": new_expiry_iso}, filters={"account_id": channel_id}, )
    except Exception as e:
        logger.error(f"token update failed for channel {channel_id}: {e}")
    return new_access_token

def shorts_schedule(channel_id, video_id, access_token):
    start_date = (datetime.now(timezone.utc) - timedelta(hours=24)).date().isoformat()
    rows = dbimp.select_rows( TABLE_NAME, select="refresh_token,token_expire", filters={"account_id": channel_id})
    row = rows[0] if rows else None
    if not row:
        return False
    refresh_token = row["refresh_token"]
    expires_at_iso = row["token_expire"]
    access_token = get_valid_access_token11(channel_id,Clientid, Clientsec, refresh_token, access_token, expires_at_iso)
    if not access_token:
        return False
    meta_resp = session.get( "https://www.googleapis.com/youtube/v3/videos", params={"part": "snippet,statistics", "id": video_id, "key": YOUTUBE_API_KEY},timeout=10,    ).json()
    item = (meta_resp.get("items") or [{}])[0]
    snippet = item.get("snippet", {})
    stats = item.get("statistics", {})
    analytics_resp = session.get( "https://youtubeanalytics.googleapis.com/v2/reports", params={ "ids": "channel==MINE", "startDate": start_date, "endDate": datetime.now(timezone.utc).date().isoformat(), "metrics": "estimatedMinutesWatched,averageViewDuration,shares,subscribersGained", "dimensions": "video", "filters": f"video=={video_id}", "access_token": access_token,}, timeout=10,     ).json()
    headers = [c["name"] for c in analytics_resp.get("columnHeaders", [])]
    row = analytics_resp.get("rows", [[]])[0] if analytics_resp.get("rows") else []
    metrics = dict(zip(headers, row))
    return (f"{video_id},{snippet.get('publishedAt')},{stats.get('viewCount')},{stats.get('likeCount')},"f"{stats.get('commentCount')},{metrics.get('shares')},{metrics.get('estimatedMinutesWatched')},"f"{metrics.get('averageViewDuration')},{metrics.get('impressions')}," f"{metrics.get('impressionsClickThroughRate')},{metrics.get('subscribersGained')}")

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

def _upload_resumable_with_retry(request_):
    response = None
    retries = 0
    while response is None:
        try:
            _status, response = request_.next_chunk()
        except HttpError as e:
            if e.resp is not None and e.resp.status in RETRIABLE_STATUS_CODES and retries < RESUMABLE_UPLOAD_MAX_RETRIES:
                retries += 1
                time.sleep(min(2 ** retries,16))
                continue
            raise
        except (ConnectionError, TimeoutError, OSError):
            if retries < RESUMABLE_UPLOAD_MAX_RETRIES:
                retries += 1
                time.sleep(min(2 ** retries,16))
                continue
            raise
    return response

def post_later(channel_id, file_id, text1, text2, text3):
    channel_ids = json.loads(channel_id[0])
    chann = channel_ids[0]
    rows = dbimp.select_rows(TABLE_NAME,select="id",filters={"account_id":chann})
    if not rows :
        return False
    user_id = rows[0]["id"]
    drive_service = dpp.get_drive_service(user_id)
    tmp_path = None
    try:
        tmp_path, mimetype, name = dpp.download_drive_file_to_temp(drive_service, file_id)
    except Exception as e:
        logger.error(f"unable to download the file {file_id} from the drive due to {e}")
    if not tmp_path:
        logger.error(f"post_later: unable to download drive file {file_id}")
        return False
    video_ids = []
    try:
        for chan_id in channel_ids :
            creds = get_youtube_credentials_for_account_web(chan_id)
            if not creds:
                logger.error(f"post_later: no credentials found for channel {chan_id}")
                continue
            try:
                response = upload_video_to_youtube_channel( creds, tmp_path, mimetype, title=text1, description=text2, tags=text3, )
                video_id = response.get("id")
            except Exception as e:
                logger.error(f"post_later: upload failed for channel {chan_id}: {e}")
                continue
            if not video_id:
                logger.error(f"post_later: no video id returned for channel {chan_id}")
                continue
            video_ids.append(video_id)
            try:
                shorts_query(chan_id, creds.token, video_id, "shorts")
            except Exception as e:
                logger.error(f"shorts_query scheduling failed for channel {chan_id}: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        rollback_drive(service=drive_service,file_ids=[file_id])
    return video_ids[0] if video_ids else False

def rollback_drive(service, file_ids):
    if not file_ids:
        return
    if isinstance(file_ids, str):
        file_ids = [file_ids]
    logger.info(f"rolling back {len(file_ids)} drive file(s)")
    for file_id in file_ids:
        try:
            dpp.deleteFile(service, file_id)
        except Exception as e:
            logger.warning(f"rollback delete failed for drive file {file_id}: {e}")

def _publish_to_channel(token, user_id, channel_id, upload_tmp_path, mimetype, caption, description, tags):
    creds = get_youtube_credentials_for_account(token, user_id, channel_id)
    if not creds:
        logger.error(f"no credentials for channel {channel_id}")
        return None
    try:
        response = upload_video_to_youtube_channel(creds, upload_tmp_path, mimetype, title=caption, description=description, tags=tags)
        video_id = response.get("id")
    except Exception:
        logger.exception(f"upload failed for channel {channel_id}")
        return None
    if not video_id:
        logger.error(f"no video id returned for channel {channel_id}")
        return None
    try:
        shorts_query(channel_id, creds.token, video_id, "shorts")
    except Exception as e:
        logger.warning(f"shorts_query scheduling failed for channel {channel_id}: {e}")
    return video_id

def _upload_one_account(account_ids, token, user_id, upload_tmp_path, mimetype, caption, description, tags, publish_now, timee):
    if not publish_now:
        service = dpp.get_drive_service(user_id)
        created_file, err = dpp.upload_path_to_drive( service, upload_tmp_path, os.path.basename(upload_tmp_path), mimetype, )
        if err is not None or not created_file:
            logger.error("unable to upload to the drive")
            return {"status": False, "state": "failed", "error": "unable to save the video for scheduling"}
        channel_id  = json.dumps(account_ids)
        sccc.insert_post( user_id=channel_id, scheduled_time=timee, access_token="", typeee="Shorts_later", text1=caption, text2=description, text3=tags, media_id=created_file.get("id"), )
        return {"status": True, "state": "scheduled", "accounts": account_ids, "scheduled_time": timee.isoformat()}
    failed_one = 0
    uploaded = []
    failed = []
    for account_id in account_ids :
        if failed_one >= MAX_FAILURE :
            logger.error(f"too many failures for user {user_id}, uploaded {uploaded}, skipped the rest")
            failed.append(account_id)
            continue
        video_id = _publish_to_channel(token, user_id, account_id, upload_tmp_path, mimetype, caption, description, tags)
        if not video_id :
            failed_one += 1
            failed.append(account_id)
            logger.error(f"failed to upload the shorts for account_id {account_id}")
            continue
        uploaded.append({"account_id": account_id, "video_id": video_id})
    return {"status": bool(uploaded), "state": "published" if uploaded else "failed", "uploaded": uploaded, "failed": failed}

def upload_video_to_youtube_channel(creds, tmp_path, mimetype, title, description="", tags=None, category_id="22", privacy_status="public"):
    youtube_service = build("youtube", "v3", credentials=creds, cache_discovery=False)
    media_file = MediaFileUpload(tmp_path, mimetype=mimetype, chunksize=10 * 1024 * 1024, resumable=True)
    body = { "snippet": {"title": title, "description": description, "tags": tags or [], "categoryId": category_id},"status": {"privacyStatus": privacy_status}, }
    request_ = youtube_service.videos().insert(part="snippet,status", body=body, media_body=media_file)
    return _upload_resumable_with_retry(request_)

@app.route("/auth/login", methods=['POST'])
def connect_youtube():
    body = request.get_json(silent=True) or {}
    token = request.cookies.get("token")
    if not token:
        return _err("'token' is required", 400)
    tokench = au.process(token=token)
    if not tokench["status"]:
        return _err("auth failed", 403, reason=tokench["reason"])
    user_id = tokench["user_id"]
    state = serializer.dumps(user_id)
    flow = build_flow()
    auth_url, _ = flow.authorization_url(access_type="offline", prompt="consent", state=state)
    try:
        try:
            dbimp.delete_rows("tableverify", {"id": user_id, "platform": "youtube"})
        except Exception:
            pass
        dbimp.insert_rows( "tableverify",{"id": user_id, "platform": "youtube", "code": flow.code_verifier})
    except Exception:
        logger.exception("failed to store pkce verifier")
        return _err("could not start login", 500)
    return jsonify({"status": True, "auth_url": auth_url}), 200

@app.route("/auth/callback", methods=['GET'])
def youtube_oauth_callback():
    state = request.args.get("state")
    code = request.args.get("code")
    if not code:
        return _err("missing code", 400, details=request.args.get("error"))
    if not state:
        return _err("missing state", 400)
    try:
        user_id = serializer.loads(state, max_age=STATE_MAX_AGE)
    except SignatureExpired:
        return _err("state expired, please reconnect", 400)
    except BadSignature:
        return _err("invalid state", 400)
    rows = dbimp.select_rows("tableverify", select="code", filters={"id": user_id, "platform": "youtube"})
    if not rows:
        return _err("no login in progress, please reconnect", 400)
    verifier = rows[0]["code"]
    try:  
        dbimp.delete_rows("tableverify", {"id": user_id, "platform": "youtube"})
    except Exception:
        logger.warning(f"unable to delete verifier for {user_id} youtube")
    try:
        flow = build_flow()
        flow.code_verifier = verifier
        flow.fetch_token(code=code)
    except Exception:
        logger.exception("token exchange failed")
        return _err("token exchange failed, please reconnect", 401)
    creds = flow.credentials
    try:
        youtube = build("youtube", "v3", credentials=creds)
        channel = youtube.channels().list(part="snippet", mine=True).execute()
    except Exception:
        logger.exception("youtube channel lookup failed")
        return _err("youtube error", 502)
    items = channel.get("items", [])
    if not items:
        return _err("no_youtube_channel", 400, detail="authenticated Google account has no YouTube channel")
    channel_title = items[0]["snippet"]["title"]
    channel_id = items[0]["id"]
    try:
        save_youtube_account_web(user_id, channel_id, channel_title, creds)
    except Exception as e:
        logger.exception("save_youtube_account failed")
        return _err("could not save account", 500)
    return redirect(homepage, code=302)

@app.route("/upload/short", methods=["POST"])
@limiter.limit("3 per minute")
def upload():
    data = request.form
    token = request.cookies.get("token")
    if not token:
        return _err("'token' is required", 400)
    tokench = au.process(token=token)
    if not tokench["status"]:
        return _err("auth failed", 403, reason=tokench["reason"])
    user_id = tokench["user_id"]
    publish = data.get("publish", "true")
    timee_raw = data.get("time")
    publish_now = str(publish).strip().lower() == "true"
    accounts = list(dict.fromkeys(a.strip() for a in data.getlist("account_id") if isinstance(a, str) and a.strip()))
    if not accounts:
        return _err("'account_id' is required (one or more connected channel ids)", 400)
    now_dt = datetime.now(timezone.utc)
    timee = None
    if not publish_now:
        timee = parse_datetime(timee_raw)
        if timee is None:
            return _err("invalid or missing date/time", 400)
        lb = now_dt + timedelta(seconds=180)
        up = now_dt + timedelta(hours=72)
        if timee < lb or timee > up:
            return _err("invalid time for the posting", 400)
    uploaded_file = request.files.get("file")
    if not uploaded_file or uploaded_file.filename == "":
        return _err("file required (form-data field: file)", 400)
    uploaded_file.stream.seek(0, os.SEEK_END)
    size = uploaded_file.stream.tell()
    uploaded_file.stream.seek(0)
    if size == 0:
        return _err("file is empty", 400)
    if size > MAX_VIDEO_SIZE:
        return _err(f"file exceeds max size of {MAX_VIDEO_SIZE} bytes", 413)
    head = uploaded_file.stream.read(2048)
    uploaded_file.stream.seek(0)
    mime = magic.from_buffer(head, mime=True)
    if mime not in ALLOWED_MIME_TYPES:
        return _err(f"unsupported file type: {mime}", 415)
    if not lmmm.checkk(tokench["token"],user_id,now_dt.isoformat(),len(accounts)):
        return _err("limit has been reached", 429)
    upload_tmp_path = None
    try:
        suffix = os.path.splitext(uploaded_file.filename)[1] or ".mp4"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            upload_tmp_path = tmp.name
            uploaded_file.save(tmp.name)
    except Exception:
        logger.exception(f"failed to save the tempfile for the user {user_id}")
        if upload_tmp_path and os.path.exists(upload_tmp_path):
            os.remove(upload_tmp_path)
        return _err("could not process the file", 500)
    caption = data.get("caption") or ""
    description = data.get("description") or ""
    tags = [t.strip() for t in (data.get("tags") or "").split(",") if t.strip()]
    random_uuid = str(uuid.uuid4())
    _set_job_state(random_uuid, {"status": None, "state": "processing"})
    try:
        executor.submit(upload_short_job, upload_tmp_path, mime, caption, description, tags, accounts, token, user_id, publish_now, timee, random_uuid)
    except Exception:
        logger.exception(f"failed to queue the upload for shorts for {accounts} from the user {user_id}")
        if os.path.exists(upload_tmp_path):
            os.remove(upload_tmp_path)
        return _err("could not queue the upload", 500)
    return jsonify({"status":True, "upload_id":random_uuid}), 202
    
def upload_short_job(upload_tmp_path, mimetype, caption, description, tags, accounts, token, user_id, publish_now, timee, random_uuid):
    try:
        if not media.process_video(upload_tmp_path,MAX_SHORT_SECONDS):
            logger.info(f"videos unable to parse seconds for user {user_id}")
            _set_job_state(random_uuid, {"status": False, "state": "failed", "error": "video is corrupted or longer than the shorts limit"})
            return 
        x = _upload_one_account(accounts, token, user_id, upload_tmp_path, mimetype, caption, description, tags, publish_now, timee)
        if not x["status"] :
            logger.info(f"fail to post the user shorts {accounts}")
        _set_job_state(random_uuid, x)
    except Exception:
        logger.exception(f"upload job crashed for user {user_id}")
        _set_job_state(random_uuid, {"status": False, "state": "failed", "error": "upload crashed"})
    finally:
        if upload_tmp_path and os.path.exists(upload_tmp_path):
            os.remove(upload_tmp_path)

@app.route("/shorts", methods=["POST"])
@limiter.limit("10 per minute")
def fetch_shorts():
    data = request.get_json(silent=True) or {}
    token = request.cookies.get("token") 
    account_name = data.get("name")
    if not token or not account_name:
        return _err("'token' and 'name' are required", 400)
    tokench = au.process(token=token)
    if not tokench["status"]:
        return _err("auth failed", 403, reason=tokench["reason"])
    rows = dbimp.select_rows( TABLE_NAME, select="account_id", filters={"id": tokench["user_id"], "channel_title": account_name},    )
    if not rows:
        return _err("account not found", 404)
    channel_id = rows[0]["account_id"]
    try:
        channel_resp = session.get( f"{YOUTUBE_DATA_URL}/channels", params={"part": "contentDetails", "id": channel_id, "key": YOUTUBE_API_KEY}, timeout=10, )
        channel_resp.raise_for_status()
        channel_items = channel_resp.json().get("items", [])
        if not channel_items:
            return _err("channel not found on youtube", 404)
        uploads_playlist_id = channel_items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        video_ids = []
        page_token = None
        while True:
            params = {"part": "contentDetails", "playlistId": uploads_playlist_id, "maxResults": 50, "key": YOUTUBE_API_KEY}
            if page_token:
                params["pageToken"] = page_token
            playlist_resp = session.get(f"{YOUTUBE_DATA_URL}/playlistItems", params=params, timeout=10)
            playlist_resp.raise_for_status()
            data = playlist_resp.json()
            video_ids.extend(item["contentDetails"]["videoId"] for item in data.get("items", []))
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        shorts = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i: i + 50]
            videos_resp = session.get( f"{YOUTUBE_DATA_URL}/videos", params={"part": "snippet,contentDetails,statistics", "id": ",".join(batch), "key": YOUTUBE_API_KEY}, timeout=10, )
            videos_resp.raise_for_status()
            for item in videos_resp.json().get("items", []):
                seconds = int(isodate.parse_duration(item["contentDetails"]["duration"]).total_seconds())
                if seconds <= MAX_SHORT_SECONDS:
                    shorts.append({ "video_id": item["id"], "published_at": item["snippet"]["publishedAt"], "caption": item["snippet"]["title"], "thumbnail": item["snippet"]["thumbnails"]["high"]["url"], "views": item["statistics"].get("viewCount", 0), "likes": item["statistics"].get("likeCount", 0), "comments": item["statistics"].get("commentCount", 0), "duration_seconds": seconds,})
    except requests.RequestException:
        logger.exception(f"youtube api failed while fetching shorts for {channel_id}")
        return _err("youtube api error", 502)
    except Exception:
        logger.exception(f"fetch shorts crashed for {channel_id}")
        return _err("could not fetch shorts", 500)
    return jsonify({"status": True, "shorts": shorts}) , 200

@app.route("/post-check", methods=["POST"])
@limiter.limit("20 per minute")
def valkey_check():
    data = request.get_json(silent=True) or {}
    token = request.cookies.get("token")
    post_id = data.get("post_id")
    if not token or not post_id :
        return _err("post_id and token is required", 400)
    tokench = au.process(token=token)
    if not tokench["status"]:
        return _err("auth failed", 403, reason=tokench["reason"])
    valkey_cache = dbimp.cache.get(post_id)
    if valkey_cache is None:
        return _err("post not found or expired", 404)
    if isinstance(valkey_cache, bytes):
        valkey_cache = valkey_cache.decode()
    try:
        valkey_cache = json.loads(valkey_cache)
    except (ValueError, TypeError):
        pass
    return jsonify({"status":True ,"result":valkey_cache}) , 200

if __name__ == "__main__":
    app.run(debug=True, port=5000)